"""Review journal contracts for ai-service platform reviews."""

import hashlib
import json
import uuid
from decimal import Decimal
from pathlib import Path

import pytest

from hypermesh_service.ai_review import (
    ReviewError,
    compute_attempt_cost,
    lookup_model_rates,
    PostgresReviewJournal,
)


@pytest.fixture
def review_engine(postgres_sync_url):
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    schema = "plane_review_" + uuid.uuid4().hex
    engine = create_engine(postgres_sync_url)
    with engine.begin() as db:
        db.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        db.exec_driver_sql(f'SET search_path TO "{schema}"')
        migrations = Path(__file__).resolve().parents[1] / "src/hypermesh_service/migrations"
        db.exec_driver_sql(migrations.joinpath("0083.sql").read_text())
    scoped_url = make_url(postgres_sync_url).update_query_dict({"options": f"-csearch_path={schema}"})
    scoped = create_engine(scoped_url)
    dsn = scoped_url.set(drivername="postgresql").render_as_string(hide_password=False)
    try:
        yield scoped, dsn
    finally:
        scoped.dispose()
        with engine.begin() as db:
            db.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')


def test_lookup_model_rates_exact_and_default(monkeypatch):
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps(
            {
                "named": {"input_per_million": "1.5", "output_per_million": "2.25", "complete_flat_usd": "0"},
                "default": {"input_per_million": "0.01", "output_per_million": "0.02", "complete_flat_usd": "0.001"},
            }
        ),
    )
    rates = lookup_model_rates(["named", "fallback"])
    assert rates["named"] == {
        "input_per_million": "1.5",
        "output_per_million": "2.25",
        "complete_flat_usd": "0",
        "via_default": False,
    }
    assert rates["fallback"]["via_default"] is True
    assert rates["fallback"]["input_per_million"] == "0.01"
    assert rates["fallback"]["complete_flat_usd"] == "0.001"


def test_lookup_model_rates_zero_explicit(monkeypatch):
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"zero": {"input_per_million": "0", "output_per_million": "0", "complete_flat_usd": "0"}}),
    )
    rates = lookup_model_rates(["zero"])
    assert rates["zero"]["input_per_million"] == "0"
    assert rates["zero"]["via_default"] is False


def test_lookup_model_rates_rejects_unknown_without_default(monkeypatch):
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"other": {"input_per_million": "1", "output_per_million": "1"}}),
    )
    with pytest.raises(ReviewError, match="unavailable") as exc:
        lookup_model_rates(["missing-id"])
    assert "missing-id" in exc.value.http_detail
    assert "AI_REVIEW_MODEL_COSTS_JSON" in exc.value.http_detail


def test_lookup_model_rates_requires_non_empty_list(monkeypatch):
    monkeypatch.setenv("AI_REVIEW_MODEL_COSTS_JSON", json.dumps({"default": {"input_per_million": "0"}}))
    with pytest.raises(ReviewError, match="invalid_request"):
        lookup_model_rates([])


def test_complete_flat_cost(monkeypatch):
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"review-model": {"complete_flat_usd": "0.00042"}}),
    )
    cost = compute_attempt_cost(model="review-model", input_tokens=100, output_tokens=20, outcome="complete")
    assert cost == Decimal("0.00042")


def test_compute_attempt_cost_requires_operator_rates(monkeypatch):
    monkeypatch.delenv("AI_REVIEW_MODEL_COSTS_JSON", raising=False)
    with pytest.raises(ReviewError, match="unavailable") as exc:
        compute_attempt_cost(model="m", input_tokens=1, output_tokens=1, outcome="complete")
    assert "AI_REVIEW_MODEL_COSTS_JSON" in exc.value.http_detail


@pytest.mark.asyncio
async def test_begin_attempt_rejects_missing_cost_config(review_engine, monkeypatch):
    _engine, dsn = review_engine
    monkeypatch.delenv("AI_REVIEW_MODEL_COSTS_JSON", raising=False)
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresReviewJournal(dsn)
    fp = hashlib.sha256(b"cfg").hexdigest()
    await journal.prepare(
        tenant, request_id, input_fingerprint=fp, review_class="aiuditor.review", subject={"tenant_id": str(tenant)},
    )
    with pytest.raises(ReviewError, match="unavailable") as exc:
        await journal.begin_attempt(tenant, request_id, attempt=1, platform_only=False)
    assert "AI_REVIEW_MODEL_COSTS_JSON" in exc.value.http_detail
    assert exc.value.code == "unavailable"


@pytest.mark.asyncio
async def test_begin_attempt_rejects_non_numeric_rates(review_engine, monkeypatch):
    _engine, dsn = review_engine
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"default": {"input_per_million": "not-a-number", "output_per_million": "0"}}),
    )
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresReviewJournal(dsn)
    fp = hashlib.sha256(b"rates").hexdigest()
    await journal.prepare(
        tenant, request_id, input_fingerprint=fp, review_class="aiuditor.review", subject={"tenant_id": str(tenant)},
    )
    with pytest.raises(ReviewError, match="unavailable") as exc:
        await journal.begin_attempt(tenant, request_id, attempt=1, platform_only=False)
    assert exc.value.http_detail == "AI_REVIEW_MODEL_COSTS_JSON is invalid"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rates_json",
    [
        json.dumps({"default": {"input_per_million": "-1", "output_per_million": "0"}}),
        json.dumps({"default": {"input_per_million": "Infinity", "output_per_million": "0"}}),
    ],
)
async def test_begin_attempt_rejects_negative_or_non_finite_rates(
    review_engine, monkeypatch, rates_json,
):
    _engine, dsn = review_engine
    monkeypatch.setenv("AI_REVIEW_MODEL_COSTS_JSON", rates_json)
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresReviewJournal(dsn)
    fp = hashlib.sha256(b"bad-rates").hexdigest()
    await journal.prepare(
        tenant, request_id, input_fingerprint=fp, review_class="aiuditor.review", subject={"tenant_id": str(tenant)},
    )
    with pytest.raises(ReviewError, match="unavailable") as exc:
        await journal.begin_attempt(tenant, request_id, attempt=1, platform_only=False)
    assert exc.value.http_detail == "AI_REVIEW_MODEL_COSTS_JSON is invalid"


@pytest.mark.asyncio
async def test_begin_attempt_with_model_rejects_missing_rate(review_engine, monkeypatch):
    _engine, dsn = review_engine
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"other-model": {"input_per_million": "1", "output_per_million": "1"}}),
    )
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresReviewJournal(dsn)
    fp = hashlib.sha256(b"pre-call").hexdigest()
    await journal.prepare(
        tenant, request_id, input_fingerprint=fp, review_class="aiuditor.review", subject={"tenant_id": str(tenant)},
    )
    with pytest.raises(ReviewError, match="unavailable") as exc:
        await journal.begin_attempt(
            tenant, request_id, attempt=1, platform_only=False, model="no-rate",
        )
    assert "no-rate" in exc.value.http_detail


@pytest.mark.asyncio
async def test_begin_attempt_without_model_stays_compatible(review_engine, monkeypatch):
    _engine, dsn = review_engine
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"default": {"input_per_million": "1", "output_per_million": "1"}}),
    )
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresReviewJournal(dsn)
    fp = hashlib.sha256(b"legacy").hexdigest()
    await journal.prepare(
        tenant, request_id, input_fingerprint=fp, review_class="aiuditor.review", subject={"tenant_id": str(tenant)},
    )
    assert (
        await journal.begin_attempt(tenant, request_id, attempt=1, platform_only=False)
        == {"accepted": True}
    )


@pytest.mark.asyncio
async def test_begin_attempt_with_model_accepts_via_default(review_engine, monkeypatch):
    _engine, dsn = review_engine
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"default": {"input_per_million": "0.5", "output_per_million": "0.5"}}),
    )
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresReviewJournal(dsn)
    fp = hashlib.sha256(b"selected").hexdigest()
    await journal.prepare(
        tenant, request_id, input_fingerprint=fp, review_class="aiuditor.review", subject={"tenant_id": str(tenant)},
    )
    assert (
        await journal.begin_attempt(
            tenant, request_id, attempt=1, platform_only=False, model="registry-pick",
        )
        == {"accepted": True}
    )


@pytest.mark.asyncio
async def test_measured_rejects_unknown_model_without_default(review_engine, monkeypatch):
    _engine, dsn = review_engine
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"other-model": {"input_per_million": "1", "output_per_million": "1"}}),
    )
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresReviewJournal(dsn)
    fp = hashlib.sha256(b"model").hexdigest()
    await journal.prepare(
        tenant, request_id, input_fingerprint=fp, review_class="aiuditor.review", subject={"tenant_id": str(tenant)},
    )
    await journal.begin_attempt(tenant, request_id, attempt=1, platform_only=False)
    with pytest.raises(ReviewError, match="unavailable") as exc:
        await journal.measured(
            tenant, request_id, attempt=1, outcome="complete", model="m", provider="p",
            input_tokens=1, output_tokens=1, platform_only=False,
        )
    assert "m" in exc.value.http_detail
    assert "AI_REVIEW_MODEL_COSTS_JSON" in exc.value.http_detail


@pytest.mark.asyncio
async def test_zero_rates_allowed_via_explicit_config(review_engine, monkeypatch):
    _engine, dsn = review_engine
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"free-model": {"input_per_million": "0", "output_per_million": "0"}}),
    )
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresReviewJournal(dsn)
    fp = hashlib.sha256(b"free").hexdigest()
    await journal.prepare(
        tenant, request_id, input_fingerprint=fp, review_class="aiuditor.review", subject={"tenant_id": str(tenant)},
    )
    await journal.begin_attempt(tenant, request_id, attempt=1, platform_only=False)
    measured = await journal.measured(
        tenant, request_id, attempt=1, outcome="complete", model="free-model", provider="p",
        input_tokens=1000, output_tokens=1000, platform_only=False,
    )
    assert measured["cost_usd"] == "0"


@pytest.mark.asyncio
async def test_rules_only_finish_without_cost_config(review_engine, monkeypatch):
    _engine, dsn = review_engine
    monkeypatch.delenv("AI_REVIEW_MODEL_COSTS_JSON", raising=False)
    monkeypatch.setenv("AI_REVIEW_FUNDING_ENABLED", "false")
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresReviewJournal(dsn)
    fp = hashlib.sha256(b"rules").hexdigest()
    with pytest.raises(ReviewError, match="review_funding_exhausted"):
        await journal.prepare(
            tenant, request_id, input_fingerprint=fp, review_class="aiuditor.review", subject={"tenant_id": str(tenant)},
        )
    finished = await journal.finish(
        tenant, request_id, status="deterministic_only", reason="review_funding_exhausted",
        attempts=0, model_used=None, usage={"input_tokens": 0, "output_tokens": 0},
    )
    assert finished["stage"] == "complete"


@pytest.mark.asyncio
async def test_customer_review_attempts_and_usage(review_engine, monkeypatch):
    engine, dsn = review_engine
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps(
            {
                "default": {"input_per_million": "0.01", "output_per_million": "0.01"},
                "review-model": {"complete_flat_usd": "0.00042"},
            }
        ),
    )
    tenant = uuid.uuid4()
    request_id = uuid.uuid4()
    journal = PostgresReviewJournal(dsn)
    subject = {"tenant_id": str(tenant), "user_id": str(uuid.uuid4())}
    fp = hashlib.sha256(b"input").hexdigest()

    prepared = await journal.prepare(
        tenant, request_id, input_fingerprint=fp, review_class="aiuditor.review", subject=subject,
    )
    assert prepared["stage"] == "prepared"
    assert (
        await journal.begin_attempt(tenant, request_id, attempt=1, platform_only=False)
        == {"accepted": True}
    )
    measured = await journal.measured(
        tenant, request_id, attempt=1, outcome="complete", model="review-model", provider="fixture",
        input_tokens=100, output_tokens=20, platform_only=False,
    )
    assert measured["cost_usd"] == "0.00042"
    assert measured["platform_only"] is False
    finished = await journal.finish(
        tenant, request_id, status="decided", reason=None, attempts=1, model_used="review-model",
        usage={"input_tokens": 100, "output_tokens": 20, "cost_usd": "0.00042"},
    )
    assert finished["stage"] == "complete"
    assert finished["usage"]["cost_usd"] == "0.00042"

    from sqlalchemy import text

    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :t, true)"), {"t": str(tenant)})
        attempts = db.execute(text("SELECT attempt, platform_only, cost_usd FROM plane_ai_review_attempts")).all()
        usage = db.execute(text("SELECT cost_usd FROM plane_ai_review_usage")).scalar()
    assert len(attempts) == 1
    assert attempts[0].platform_only is False
    assert usage == Decimal("0.00042")


@pytest.mark.asyncio
async def test_internal_evaluation_is_platform_only(review_engine, monkeypatch):
    engine, dsn = review_engine
    monkeypatch.setenv("AI_REVIEW_MODEL_COSTS_JSON", json.dumps({"default": {"complete_flat_usd": "0.001"}}))
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresReviewJournal(dsn)
    fp = hashlib.sha256(b"x").hexdigest()
    await journal.prepare(tenant, request_id, input_fingerprint=fp, review_class="aiuditor.internal_evaluation",
                          subject={"tenant_id": str(tenant)})
    await journal.begin_attempt(tenant, request_id, attempt=1, platform_only=True)
    measured = await journal.measured(
        tenant, request_id, attempt=1, outcome="complete", model="m", provider="p",
        input_tokens=1, output_tokens=1, platform_only=True,
    )
    assert measured["platform_only"] is True
    finished = await journal.finish(
        tenant, request_id, status="decided", reason=None, attempts=1, model_used="m",
        usage={"input_tokens": 1, "output_tokens": 1, "cost_usd": "0"},
    )
    assert finished["usage"]["cost_usd"] == "0"
    from sqlalchemy import text
    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :t, true)"), {"t": str(tenant)})
        assert db.execute(text("SELECT count(*) FROM plane_ai_review_usage")).scalar() == 0


@pytest.mark.asyncio
async def test_duplicate_begin_attempt_conflicts(review_engine, monkeypatch):
    _engine, dsn = review_engine
    monkeypatch.setenv("AI_REVIEW_MODEL_COSTS_JSON", json.dumps({"default": {"complete_flat_usd": "0"}}))
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresReviewJournal(dsn)
    fp = hashlib.sha256(b"y").hexdigest()
    await journal.prepare(tenant, request_id, input_fingerprint=fp, review_class="aiuditor.review",
                          subject={"tenant_id": str(tenant)})
    await journal.begin_attempt(tenant, request_id, attempt=1, platform_only=False)
    with pytest.raises(ReviewError, match="attempt_conflict"):
        await journal.begin_attempt(tenant, request_id, attempt=1, platform_only=False)


@pytest.mark.asyncio
async def test_finish_rejects_unmeasured_begun_attempt(review_engine, monkeypatch):
    _engine, dsn = review_engine
    monkeypatch.setenv("AI_REVIEW_MODEL_COSTS_JSON", json.dumps({"default": {"complete_flat_usd": "0"}}))
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresReviewJournal(dsn)
    fp = hashlib.sha256(b"unmeasured").hexdigest()
    await journal.prepare(
        tenant, request_id, input_fingerprint=fp, review_class="aiuditor.review", subject={"tenant_id": str(tenant)},
    )
    await journal.begin_attempt(tenant, request_id, attempt=1, platform_only=False)
    with pytest.raises(ReviewError, match="conflict"):
        await journal.finish(
            tenant, request_id, status="ok", reason=None, attempts=1, model_used="m",
            usage={"input_tokens": 1, "output_tokens": 1},
        )


@pytest.mark.asyncio
async def test_failed_first_attempt_platform_only_customer_cost(review_engine, monkeypatch):
    _engine, dsn = review_engine
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"default": {"input_per_million": "10", "output_per_million": "10"}}),
    )
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresReviewJournal(dsn)
    fp = hashlib.sha256(b"z").hexdigest()
    await journal.prepare(tenant, request_id, input_fingerprint=fp, review_class="aiuditor.review",
                          subject={"tenant_id": str(tenant)})
    await journal.begin_attempt(tenant, request_id, attempt=1, platform_only=False)
    measured_one = await journal.measured(
        tenant, request_id, attempt=1, outcome="invalid_json", model="m", provider="p",
        input_tokens=10, output_tokens=2, platform_only=True,
    )
    assert measured_one["platform_only"] is True
    await journal.begin_attempt(tenant, request_id, attempt=2, platform_only=False)
    measured_two = await journal.measured(
        tenant, request_id, attempt=2, outcome="complete", model="m", provider="p",
        input_tokens=5, output_tokens=1, platform_only=False,
    )
    assert Decimal(measured_two["cost_usd"]) > 0
    finished = await journal.finish(
        tenant, request_id, status="unavailable", reason="invalid_json", attempts=2, model_used="m",
        usage={"input_tokens": 15, "output_tokens": 3, "cost_usd": "0"},
    )
    assert Decimal(finished["usage"]["cost_usd"]) == Decimal(measured_two["cost_usd"])


@pytest.mark.asyncio
async def test_tenant_isolation(review_engine, monkeypatch):
    _engine, dsn = review_engine
    monkeypatch.setenv("AI_REVIEW_MODEL_COSTS_JSON", json.dumps({"default": {"complete_flat_usd": "0"}}))
    tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
    request_id = uuid.uuid4()
    journal = PostgresReviewJournal(dsn)
    fp = hashlib.sha256(b"t").hexdigest()
    await journal.prepare(tenant_a, request_id, input_fingerprint=fp, review_class="aiuditor.review",
                          subject={"tenant_id": str(tenant_a)})
    with pytest.raises(ReviewError, match="not_found"):
        await journal.read(tenant_b, request_id)


@pytest.mark.asyncio
async def test_stale_prepared_session_expires(review_engine, monkeypatch):
    _engine, dsn = review_engine
    monkeypatch.setenv("AI_REVIEW_MODEL_COSTS_JSON", json.dumps({"default": {"complete_flat_usd": "0"}}))
    monkeypatch.setenv("AI_REVIEW_SESSION_STALE_SECONDS", "1")
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresReviewJournal(dsn)
    fp = hashlib.sha256(b"stale").hexdigest()
    await journal.prepare(tenant, request_id, input_fingerprint=fp, review_class="aiuditor.review",
                          subject={"tenant_id": str(tenant)})
    import time
    time.sleep(1.1)
    with pytest.raises(ReviewError, match="not_found"):
        await journal.read(tenant, request_id)


@pytest.mark.asyncio
async def test_funding_disabled_blocks_running_prepare_resume(review_engine, monkeypatch):
    _engine, dsn = review_engine
    monkeypatch.setenv("AI_REVIEW_FUNDING_ENABLED", "true")
    monkeypatch.setenv("AI_REVIEW_MODEL_COSTS_JSON", json.dumps({"default": {"complete_flat_usd": "0"}}))
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresReviewJournal(dsn)
    fp = hashlib.sha256(b"resume").hexdigest()
    await journal.prepare(
        tenant, request_id, input_fingerprint=fp, review_class="aiuditor.review", subject={"tenant_id": str(tenant)},
    )
    await journal.begin_attempt(tenant, request_id, attempt=1, platform_only=True)
    await journal.measured(
        tenant, request_id, attempt=1, outcome="refused", model="m", provider="p",
        input_tokens=1, output_tokens=1, platform_only=True,
    )
    monkeypatch.setenv("AI_REVIEW_FUNDING_ENABLED", "false")
    with pytest.raises(ReviewError, match="review_funding_exhausted"):
        await journal.prepare(
            tenant, request_id, input_fingerprint=fp, review_class="aiuditor.review", subject={"tenant_id": str(tenant)},
        )
    finished = await journal.finish(
        tenant, request_id, status="deterministic_only", reason="review_funding_exhausted",
        attempts=0, model_used=None, usage={"input_tokens": 0, "output_tokens": 0},
    )
    assert finished["stage"] == "complete"


@pytest.mark.asyncio
async def test_funding_disabled_prepare_persists_session_for_finish(review_engine, monkeypatch):
    _engine, dsn = review_engine
    monkeypatch.setenv("AI_REVIEW_FUNDING_ENABLED", "false")
    monkeypatch.setenv("AI_REVIEW_MODEL_COSTS_JSON", json.dumps({"default": {"complete_flat_usd": "0"}}))
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresReviewJournal(dsn)
    fp = hashlib.sha256(b"rules-only").hexdigest()
    with pytest.raises(ReviewError, match="review_funding_exhausted"):
        await journal.prepare(
            tenant, request_id, input_fingerprint=fp, review_class="aiuditor.review", subject={"tenant_id": str(tenant)},
        )
    row = await journal.read(tenant, request_id)
    assert row["stage"] == "prepared"
    assert row["input_fingerprint"] == fp
    finished = await journal.finish(
        tenant,
        request_id,
        status="deterministic_only",
        reason="review_funding_exhausted",
        attempts=0,
        model_used=None,
        usage={"input_tokens": 0, "output_tokens": 0},
    )
    assert finished["stage"] == "complete"
    assert finished["status"] == "deterministic_only"
    assert finished["reason"] == "review_funding_exhausted"


@pytest.mark.asyncio
async def test_input_fingerprint_conflict(review_engine, monkeypatch):
    _engine, dsn = review_engine
    monkeypatch.setenv("AI_REVIEW_FUNDING_ENABLED", "true")
    monkeypatch.setenv("AI_REVIEW_MODEL_COSTS_JSON", json.dumps({"default": {"complete_flat_usd": "0"}}))
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresReviewJournal(dsn)
    await journal.prepare(tenant, request_id, input_fingerprint="a" * 64, review_class="aiuditor.review",
                          subject={"tenant_id": str(tenant)})
    with pytest.raises(ReviewError, match="input_conflict"):
        await journal.prepare(tenant, request_id, input_fingerprint="b" * 64, review_class="aiuditor.review",
                              subject={"tenant_id": str(tenant)})


@pytest.mark.asyncio
async def test_prepare_rejects_completed_session_with_different_fingerprint(review_engine, monkeypatch):
    _engine, dsn = review_engine
    monkeypatch.setenv("AI_REVIEW_MODEL_COSTS_JSON", json.dumps({"default": {"complete_flat_usd": "0"}}))
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresReviewJournal(dsn)
    fp_a = "a" * 64
    await journal.prepare(tenant, request_id, input_fingerprint=fp_a, review_class="aiuditor.review",
                          subject={"tenant_id": str(tenant)})
    await journal.finish(
        tenant, request_id, status="deterministic_only", reason="no_qualifying_reviewer",
        attempts=0, model_used=None, usage={"input_tokens": 0, "output_tokens": 0, "cost_usd": "0"},
    )
    with pytest.raises(ReviewError, match="input_conflict"):
        await journal.prepare(tenant, request_id, input_fingerprint="b" * 64, review_class="aiuditor.review",
                              subject={"tenant_id": str(tenant)})


@pytest.mark.asyncio
async def test_stale_running_rehydrates_recorded_attempts(review_engine, monkeypatch):
    import time

    _engine, dsn = review_engine
    monkeypatch.setenv("AI_REVIEW_MODEL_COSTS_JSON", json.dumps({"default": {"complete_flat_usd": "0.001"}}))
    monkeypatch.setenv("AI_REVIEW_SESSION_STALE_SECONDS", "1")
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresReviewJournal(dsn)
    fp = hashlib.sha256(b"recover").hexdigest()
    await journal.prepare(tenant, request_id, input_fingerprint=fp, review_class="aiuditor.review",
                          subject={"tenant_id": str(tenant)})
    await journal.begin_attempt(tenant, request_id, attempt=1, platform_only=False)
    measured = await journal.measured(
        tenant, request_id, attempt=1, outcome="refused", model="m", provider="p",
        input_tokens=3, output_tokens=1, platform_only=True,
    )
    time.sleep(1.1)
    await journal.prepare(tenant, request_id, input_fingerprint=fp, review_class="aiuditor.review",
                          subject={"tenant_id": str(tenant)})
    with pytest.raises(ReviewError, match="attempt_conflict"):
        await journal.begin_attempt(tenant, request_id, attempt=1, platform_only=False)
    replay = await journal.measured(
        tenant, request_id, attempt=1, outcome="refused", model="m", provider="p",
        input_tokens=3, output_tokens=1, platform_only=True,
    )
    assert replay == measured