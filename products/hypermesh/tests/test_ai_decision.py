"""Decision journal contracts for ai-service platform decision classes."""

import hashlib
import json
import uuid
from decimal import Decimal
from pathlib import Path

import pytest

from hypermesh_service.ai_decision import ENABLED_DECISION_CLASSES, PostgresDecisionJournal
from hypermesh_service.ai_review import ReviewError


MIGRATIONS = Path(__file__).resolve().parents[1] / "src/hypermesh_service/migrations"
CALLER_A = "conductor"
CALLER_B = "pricing"
DECISION_CLASS = "decision.model_review"


@pytest.fixture
def decision_engine(postgres_sync_url):
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    schema = "plane_decision_" + uuid.uuid4().hex
    engine = create_engine(postgres_sync_url)
    with engine.begin() as db:
        db.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
        db.exec_driver_sql(f'SET search_path TO "{schema}"')
        db.exec_driver_sql(MIGRATIONS.joinpath("0074.sql").read_text())
        db.exec_driver_sql(MIGRATIONS.joinpath("0084.sql").read_text())
        db.exec_driver_sql(MIGRATIONS.joinpath("0085.sql").read_text())
    scoped_url = make_url(postgres_sync_url).update_query_dict({"options": f"-csearch_path={schema}"})
    scoped = create_engine(scoped_url)
    dsn = scoped_url.set(drivername="postgresql").render_as_string(hide_password=False)
    try:
        yield scoped, dsn
    finally:
        scoped.dispose()
        with engine.begin() as db:
            db.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')


def _issue(engine, tenant, task_id, user_id, billing):
    from sqlalchemy import text

    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :t, true)"), {"t": str(tenant)})
        db.execute(text("""
            INSERT INTO ai_decision_tasks (tenant_id, caller, task_id, user_id, billing, expires_at)
            VALUES (:tenant, :caller, :task, :owner, :mode, now() + interval '1 hour')
        """), dict(tenant=tenant, caller=CALLER_A, task=task_id, owner=user_id, mode=billing))


def _prepare(journal, tenant, request_id, *, caller=CALLER_A, subject=None, fp=None):
    subject = subject or {"tenant_id": str(tenant), "user_id": str(uuid.uuid4())}
    fp = fp or hashlib.sha256(b"input").hexdigest()
    return journal.prepare(
        tenant, caller, DECISION_CLASS, request_id, input_fingerprint=fp, subject=subject,
    )


@pytest.mark.asyncio
async def test_disabled_decision_class_rejected(decision_engine, monkeypatch):
    _engine, dsn = decision_engine
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"default": {"input_per_million": "1", "output_per_million": "1"}}),
    )
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresDecisionJournal(dsn)
    assert "decision.placement_advice" not in ENABLED_DECISION_CLASSES
    with pytest.raises(ReviewError, match="invalid_request"):
        await journal.prepare(
            tenant,
            CALLER_A,
            "decision.placement_advice",
            request_id,
            input_fingerprint="a" * 64,
            subject={"tenant_id": str(tenant)},
        )


@pytest.mark.asyncio
async def test_caller_isolation(decision_engine, monkeypatch):
    _engine, dsn = decision_engine
    monkeypatch.setenv("AI_REVIEW_MODEL_COSTS_JSON", json.dumps({"default": {"complete_flat_usd": "0"}}))
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresDecisionJournal(dsn)
    fp = hashlib.sha256(b"shared-id").hexdigest()
    await _prepare(journal, tenant, request_id, caller=CALLER_A, fp=fp)
    with pytest.raises(ReviewError, match="not_found"):
        await journal.read(tenant, CALLER_B, DECISION_CLASS, request_id)


@pytest.mark.asyncio
async def test_tenant_isolation(decision_engine, monkeypatch):
    _engine, dsn = decision_engine
    monkeypatch.setenv("AI_REVIEW_MODEL_COSTS_JSON", json.dumps({"default": {"complete_flat_usd": "0"}}))
    tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
    request_id = uuid.uuid4()
    journal = PostgresDecisionJournal(dsn)
    await _prepare(journal, tenant_a, request_id)
    with pytest.raises(ReviewError, match="not_found"):
        await journal.read(tenant_b, CALLER_A, DECISION_CLASS, request_id)


@pytest.mark.asyncio
async def test_duplicate_begin_attempt_conflicts(decision_engine, monkeypatch):
    _engine, dsn = decision_engine
    monkeypatch.setenv("AI_REVIEW_MODEL_COSTS_JSON", json.dumps({"default": {"complete_flat_usd": "0"}}))
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresDecisionJournal(dsn)
    await _prepare(journal, tenant, request_id)
    await journal.begin_attempt(
        tenant, CALLER_A, DECISION_CLASS, request_id, attempt=1,
        platform_only=False, hourly_internal=False, customer_key=False,
    )
    with pytest.raises(ReviewError, match="attempt_conflict"):
        await journal.begin_attempt(
            tenant, CALLER_A, DECISION_CLASS, request_id, attempt=1,
            platform_only=False, hourly_internal=False, customer_key=False,
        )


@pytest.mark.asyncio
async def test_customer_triggered_token_usage(decision_engine, monkeypatch):
    engine, dsn = decision_engine
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"default": {"input_per_million": "1", "output_per_million": "1"}}),
    )
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    user_id = uuid.uuid4()
    task_id = uuid.uuid4()
    _issue(engine, tenant, task_id, user_id, "token")
    journal = PostgresDecisionJournal(dsn)
    subject = {
        "tenant_id": str(tenant),
        "user_id": str(user_id),
        "task_id": str(task_id),
    }
    await _prepare(journal, tenant, request_id, subject=subject)
    await journal.begin_attempt(
        tenant,
        CALLER_A,
        DECISION_CLASS,
        request_id,
        attempt=1,
        platform_only=False,
        hourly_internal=False,
        customer_key=False,
    )
    measured = await journal.measured(
        tenant,
        CALLER_A,
        DECISION_CLASS,
        request_id,
        attempt=1,
        outcome="complete",
        model="m",
        provider="p",
        input_tokens=1_000_000,
        output_tokens=0,
        platform_only=False,
        hourly_internal=False,
        customer_key=False,
    )
    assert measured["platform_only"] is False
    assert Decimal(measured["cost_usd"]) == Decimal("1")
    finished = await journal.finish(
        tenant,
        CALLER_A,
        DECISION_CLASS,
        request_id,
        status="decided",
        reason=None,
        attempts=1,
        model_used="m",
        usage={"input_tokens": 1_000_000, "output_tokens": 0},
    )
    assert Decimal(finished["usage"]["cost_usd"]) == Decimal("1")

    from sqlalchemy import text

    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :t, true)"), {"t": str(tenant)})
        usage = db.execute(
            text(
                "SELECT task_id, hourly_internal, customer_key, cost_usd"
                " FROM plane_ai_decision_usage",
            ),
        ).one()
        tokens = db.execute(text("SELECT user_id, input_tokens FROM plane_ai_usage")).one()
        attempts = db.execute(text("SELECT task_id FROM plane_ai_decision_attempts")).scalar()
    assert usage.task_id == task_id
    assert usage.hourly_internal is False
    assert usage.customer_key is False
    assert usage.cost_usd == Decimal("1")
    assert tokens.user_id == user_id
    assert tokens.input_tokens == 1_000_000
    assert attempts == task_id


@pytest.mark.asyncio
async def test_hourly_internal_customer(decision_engine, monkeypatch):
    engine, dsn = decision_engine
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"default": {"input_per_million": "2", "output_per_million": "0"}}),
    )
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresDecisionJournal(dsn)
    subject = {"tenant_id": str(tenant), "user_id": str(uuid.uuid4()), "task_id": str(uuid.uuid4())}
    _issue(engine, tenant, subject["task_id"], subject["user_id"], "hourly")
    await _prepare(journal, tenant, request_id, subject=subject)
    await journal.begin_attempt(
        tenant,
        CALLER_A,
        DECISION_CLASS,
        request_id,
        attempt=1,
        platform_only=False,
        hourly_internal=True,
        customer_key=False,
    )
    await journal.measured(
        tenant,
        CALLER_A,
        DECISION_CLASS,
        request_id,
        attempt=1,
        outcome="complete",
        model="m",
        provider="p",
        input_tokens=500_000,
        output_tokens=0,
        platform_only=False,
        hourly_internal=True,
        customer_key=False,
    )
    await journal.finish(
        tenant,
        CALLER_A,
        DECISION_CLASS,
        request_id,
        status="decided",
        reason=None,
        attempts=1,
        model_used="m",
        usage={"input_tokens": 500_000, "output_tokens": 0},
    )
    from sqlalchemy import text

    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :t, true)"), {"t": str(tenant)})
        usage = db.execute(
            text("SELECT hourly_internal, cost_usd FROM plane_ai_decision_usage"),
        ).one()
        count = db.execute(text("SELECT count(*) FROM plane_ai_usage")).scalar()
    assert usage.hourly_internal is True
    assert usage.cost_usd == Decimal("1")
    assert count == 0


@pytest.mark.asyncio
async def test_platform_initiated(decision_engine, monkeypatch):
    engine, dsn = decision_engine
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"default": {"complete_flat_usd": "0.05"}}),
    )
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresDecisionJournal(dsn)
    await _prepare(journal, tenant, request_id, subject={"tenant_id": str(tenant)})
    await journal.begin_attempt(
        tenant, CALLER_A, DECISION_CLASS, request_id, attempt=1,
        platform_only=True, hourly_internal=False, customer_key=False,
    )
    await journal.measured(
        tenant,
        CALLER_A,
        DECISION_CLASS,
        request_id,
        attempt=1,
        outcome="complete",
        model="m",
        provider="p",
        input_tokens=1,
        output_tokens=1,
        platform_only=True,
        hourly_internal=False,
        customer_key=False,
    )
    finished = await journal.finish(
        tenant,
        CALLER_A,
        DECISION_CLASS,
        request_id,
        status="decided",
        reason=None,
        attempts=1,
        model_used="m",
        usage={"input_tokens": 1, "output_tokens": 1},
    )
    assert finished["usage"]["cost_usd"] == "0"
    from sqlalchemy import text

    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :t, true)"), {"t": str(tenant)})
        usage = db.execute(text("SELECT platform_only FROM plane_ai_decision_usage")).scalar()
        assert db.execute(text("SELECT count(*) FROM plane_ai_usage")).scalar() == 0
    assert usage is True


@pytest.mark.asyncio
async def test_customer_owned_key(decision_engine, monkeypatch):
    engine, dsn = decision_engine
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"default": {"input_per_million": "3", "output_per_million": "0"}}),
    )
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresDecisionJournal(dsn)
    subject = {"tenant_id": str(tenant), "user_id": str(uuid.uuid4())}
    await _prepare(journal, tenant, request_id, subject=subject)
    await journal.begin_attempt(
        tenant,
        CALLER_A,
        DECISION_CLASS,
        request_id,
        attempt=1,
        platform_only=False,
        hourly_internal=False,
        customer_key=True,
    )
    await journal.measured(
        tenant,
        CALLER_A,
        DECISION_CLASS,
        request_id,
        attempt=1,
        outcome="complete",
        model="m",
        provider="p",
        input_tokens=1_000_000,
        output_tokens=0,
        platform_only=False,
        hourly_internal=False,
        customer_key=True,
    )
    await journal.finish(
        tenant,
        CALLER_A,
        DECISION_CLASS,
        request_id,
        status="decided",
        reason=None,
        attempts=1,
        model_used="m",
        usage={"input_tokens": 1_000_000, "output_tokens": 0},
    )
    from sqlalchemy import text

    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :t, true)"), {"t": str(tenant)})
        usage = db.execute(
            text("SELECT customer_key, cost_usd FROM plane_ai_decision_usage"),
        ).one()
        count = db.execute(text("SELECT count(*) FROM plane_ai_usage")).scalar()
    assert usage.customer_key is True
    assert usage.cost_usd == Decimal("3")
    assert count == 0


@pytest.mark.asyncio
async def test_failed_first_attempt_platform_cost(decision_engine, monkeypatch):
    engine, dsn = decision_engine
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"default": {"input_per_million": "5", "output_per_million": "5"}}),
    )
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresDecisionJournal(dsn)
    subject = {"tenant_id": str(tenant), "user_id": str(uuid.uuid4())}
    await _prepare(journal, tenant, request_id, subject=subject)
    await journal.begin_attempt(
        tenant, CALLER_A, DECISION_CLASS, request_id, attempt=1,
        platform_only=False, hourly_internal=False, customer_key=False,
    )
    first = await journal.measured(
        tenant,
        CALLER_A,
        DECISION_CLASS,
        request_id,
        attempt=1,
        outcome="invalid_json",
        model="m",
        provider="p",
        input_tokens=10,
        output_tokens=2,
        platform_only=True,
        hourly_internal=False,
        customer_key=False,
    )
    assert first["platform_only"] is True
    await journal.begin_attempt(
        tenant, CALLER_A, DECISION_CLASS, request_id, attempt=2,
        platform_only=False, hourly_internal=False, customer_key=False,
    )
    second = await journal.measured(
        tenant,
        CALLER_A,
        DECISION_CLASS,
        request_id,
        attempt=2,
        outcome="complete",
        model="m",
        provider="p",
        input_tokens=5,
        output_tokens=1,
        platform_only=False,
        hourly_internal=False,
        customer_key=False,
    )
    assert Decimal(second["cost_usd"]) > 0
    finished = await journal.finish(
        tenant,
        CALLER_A,
        DECISION_CLASS,
        request_id,
        status="unavailable",
        reason="invalid_json",
        attempts=2,
        model_used="m",
        usage={"input_tokens": 15, "output_tokens": 3},
    )
    assert Decimal(finished["usage"]["cost_usd"]) == Decimal(second["cost_usd"])
    from sqlalchemy import text

    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :t, true)"), {"t": str(tenant)})
        usage = db.execute(text("SELECT input_tokens, output_tokens FROM plane_ai_usage")).one()
    assert usage.input_tokens == 5
    assert usage.output_tokens == 1


@pytest.mark.asyncio
async def test_mixed_metering_still_records_customer_tokens(decision_engine, monkeypatch):
    engine, dsn = decision_engine
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"default": {"input_per_million": "1", "output_per_million": "0"}}),
    )
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    user_id = uuid.uuid4()
    journal = PostgresDecisionJournal(dsn)
    subject = {"tenant_id": str(tenant), "user_id": str(user_id)}
    await _prepare(journal, tenant, request_id, subject=subject)
    await journal.begin_attempt(
        tenant, CALLER_A, DECISION_CLASS, request_id, attempt=1,
        platform_only=False, hourly_internal=False, customer_key=True,
    )
    await journal.measured(
        tenant, CALLER_A, DECISION_CLASS, request_id, attempt=1, outcome="complete", model="m", provider="p",
        input_tokens=100, output_tokens=0, platform_only=False, hourly_internal=False, customer_key=True,
    )
    await journal.begin_attempt(
        tenant, CALLER_A, DECISION_CLASS, request_id, attempt=2,
        platform_only=False, hourly_internal=False, customer_key=False,
    )
    await journal.measured(
        tenant, CALLER_A, DECISION_CLASS, request_id, attempt=2, outcome="complete", model="m", provider="p",
        input_tokens=200_000, output_tokens=0, platform_only=False, hourly_internal=False, customer_key=False,
    )
    await journal.finish(
        tenant, CALLER_A, DECISION_CLASS, request_id, status="decided", reason=None, attempts=2, model_used="m",
        usage={"input_tokens": 200_100, "output_tokens": 0},
    )
    from sqlalchemy import text

    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :t, true)"), {"t": str(tenant)})
        usage = db.execute(text("SELECT input_tokens FROM plane_ai_usage")).scalar()
        flags = db.execute(text("SELECT customer_key FROM plane_ai_decision_usage")).scalar()
    assert usage == 200_000
    assert await journal.hourly_cost_usd(tenant, CALLER_A, DECISION_CLASS, request_id) == 0
    assert flags is True


@pytest.mark.asyncio
async def test_stale_recovery_preserves_unmeasured_begin_attempt(decision_engine, monkeypatch):
    import time

    engine, dsn = decision_engine
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"default": {"input_per_million": "1", "output_per_million": "0"}}),
    )
    monkeypatch.setenv("AI_REVIEW_SESSION_STALE_SECONDS", "1")
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    user_id = uuid.uuid4()
    journal = PostgresDecisionJournal(dsn)
    fp = hashlib.sha256(b"crash").hexdigest()
    subject = {"tenant_id": str(tenant), "user_id": str(user_id)}
    await journal.prepare(
        tenant, CALLER_A, DECISION_CLASS, request_id, input_fingerprint=fp, subject=subject,
    )
    await journal.begin_attempt(
        tenant, CALLER_A, DECISION_CLASS, request_id, attempt=1,
        platform_only=False, hourly_internal=False, customer_key=False,
    )
    time.sleep(1.1)
    await journal.prepare(
        tenant, CALLER_A, DECISION_CLASS, request_id, input_fingerprint=fp, subject=subject,
    )
    with pytest.raises(ReviewError, match="attempt_conflict"):
        await journal.begin_attempt(
            tenant, CALLER_A, DECISION_CLASS, request_id, attempt=1,
            platform_only=False, hourly_internal=False, customer_key=False,
        )
    await journal.measured(
        tenant, CALLER_A, DECISION_CLASS, request_id, attempt=1, outcome="complete", model="m",
        provider="p", input_tokens=50_000, output_tokens=0,
        platform_only=False, hourly_internal=False, customer_key=False,
    )
    finished = await journal.finish(
        tenant, CALLER_A, DECISION_CLASS, request_id, status="decided", reason=None,
        attempts=1, model_used="m", usage={"input_tokens": 50_000, "output_tokens": 0},
    )
    assert Decimal(finished["usage"]["cost_usd"]) > 0
    from sqlalchemy import text

    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :t, true)"), {"t": str(tenant)})
        usage_rows = db.execute(text("SELECT count(*) FROM plane_ai_decision_usage")).scalar()
        token_rows = db.execute(text("SELECT input_tokens FROM plane_ai_usage")).one()
    assert usage_rows == 1
    assert token_rows.input_tokens == 50_000


@pytest.mark.asyncio
async def test_stale_recovery_preserves_billing_subject(decision_engine, monkeypatch):
    import time

    engine, dsn = decision_engine
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"default": {"input_per_million": "1", "output_per_million": "0"}}),
    )
    monkeypatch.setenv("AI_REVIEW_SESSION_STALE_SECONDS", "1")
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    billed_user = uuid.uuid4()
    retry_user = uuid.uuid4()
    task_id = uuid.uuid4()
    journal = PostgresDecisionJournal(dsn)
    _issue(engine, tenant, task_id, billed_user, "token")
    fp = hashlib.sha256(b"billing-subject").hexdigest()
    await journal.prepare(
        tenant, CALLER_A, DECISION_CLASS, request_id, input_fingerprint=fp,
        subject={"tenant_id": str(tenant), "user_id": str(billed_user), "task_id": str(task_id)},
    )
    await journal.begin_attempt(
        tenant, CALLER_A, DECISION_CLASS, request_id, attempt=1,
        platform_only=False, hourly_internal=False, customer_key=False,
    )
    time.sleep(1.1)
    await journal.prepare(
        tenant, CALLER_A, DECISION_CLASS, request_id, input_fingerprint=fp,
        subject={"tenant_id": str(tenant), "user_id": str(retry_user)},
    )
    await journal.measured(
        tenant, CALLER_A, DECISION_CLASS, request_id, attempt=1, outcome="complete", model="m",
        provider="p", input_tokens=10_000, output_tokens=0,
        platform_only=False, hourly_internal=False, customer_key=False,
    )
    await journal.finish(
        tenant, CALLER_A, DECISION_CLASS, request_id, status="decided", reason=None,
        attempts=1, model_used="m", usage={"input_tokens": 10_000, "output_tokens": 0},
    )
    from sqlalchemy import text

    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :t, true)"), {"t": str(tenant)})
        token_user = db.execute(text("SELECT user_id FROM plane_ai_usage")).scalar()
        usage_task = db.execute(text("SELECT task_id FROM plane_ai_decision_usage")).scalar()
        attempt_task = db.execute(text("SELECT task_id FROM plane_ai_decision_attempts")).scalar()
    assert token_user == billed_user
    assert usage_task == task_id
    assert attempt_task == task_id


@pytest.mark.asyncio
async def test_stale_recovery_refreshes_running_timestamp(decision_engine, monkeypatch):
    import time

    _engine, dsn = decision_engine
    monkeypatch.setenv("AI_REVIEW_MODEL_COSTS_JSON", json.dumps({"default": {"complete_flat_usd": "0"}}))
    monkeypatch.setenv("AI_REVIEW_SESSION_STALE_SECONDS", "1")
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresDecisionJournal(dsn)
    fp = hashlib.sha256(b"timestamp").hexdigest()
    subject = {"tenant_id": str(tenant), "user_id": str(uuid.uuid4())}
    await journal.prepare(
        tenant, CALLER_A, DECISION_CLASS, request_id, input_fingerprint=fp, subject=subject,
    )
    await journal.begin_attempt(
        tenant, CALLER_A, DECISION_CLASS, request_id, attempt=1,
        platform_only=False, hourly_internal=False, customer_key=False,
    )
    time.sleep(1.1)
    await journal.prepare(
        tenant, CALLER_A, DECISION_CLASS, request_id, input_fingerprint=fp, subject=subject,
    )
    result = await journal.measured(
        tenant, CALLER_A, DECISION_CLASS, request_id, attempt=1, outcome="complete", model="m",
        provider="p", input_tokens=2, output_tokens=0, platform_only=True,
        hourly_internal=False, customer_key=False,
    )
    assert result["platform_only"] is True


@pytest.mark.asyncio
async def test_customer_tokens_recorded_per_measured_model(decision_engine, monkeypatch):
    engine, dsn = decision_engine
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"default": {"input_per_million": "1", "output_per_million": "0"}}),
    )
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresDecisionJournal(dsn)
    subject = {"tenant_id": str(tenant), "user_id": str(uuid.uuid4())}
    await _prepare(journal, tenant, request_id, subject=subject)
    await journal.begin_attempt(
        tenant, CALLER_A, DECISION_CLASS, request_id, attempt=1,
        platform_only=False, hourly_internal=False, customer_key=False,
    )
    await journal.measured(
        tenant, CALLER_A, DECISION_CLASS, request_id, attempt=1, outcome="complete", model="model-a",
        provider="p", input_tokens=1_000, output_tokens=0,
        platform_only=False, hourly_internal=False, customer_key=False,
    )
    await journal.begin_attempt(
        tenant, CALLER_A, DECISION_CLASS, request_id, attempt=2,
        platform_only=False, hourly_internal=False, customer_key=True,
    )
    await journal.measured(
        tenant, CALLER_A, DECISION_CLASS, request_id, attempt=2, outcome="complete", model="model-b",
        provider="p", input_tokens=500, output_tokens=0,
        platform_only=False, hourly_internal=False, customer_key=True,
    )
    await journal.finish(
        tenant, CALLER_A, DECISION_CLASS, request_id, status="decided", reason=None, attempts=2,
        model_used="model-b", usage={"input_tokens": 1_500, "output_tokens": 0},
    )
    from sqlalchemy import text

    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :t, true)"), {"t": str(tenant)})
        rows = db.execute(
            text("SELECT model, input_tokens FROM plane_ai_usage ORDER BY model"),
        ).all()
    assert rows == [("model-a", 1_000)]


@pytest.mark.asyncio
async def test_measured_replay_is_idempotent(decision_engine, monkeypatch):
    _engine, dsn = decision_engine
    monkeypatch.setenv("AI_REVIEW_MODEL_COSTS_JSON", json.dumps({"default": {"complete_flat_usd": "0.01"}}))
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    journal = PostgresDecisionJournal(dsn)
    await _prepare(journal, tenant, request_id)
    await journal.begin_attempt(
        tenant, CALLER_A, DECISION_CLASS, request_id, attempt=1,
        platform_only=True, hourly_internal=False, customer_key=False,
    )
    first = await journal.measured(
        tenant,
        CALLER_A,
        DECISION_CLASS,
        request_id,
        attempt=1,
        outcome="complete",
        model="m",
        provider="p",
        input_tokens=1,
        output_tokens=1,
        platform_only=True,
        hourly_internal=False,
        customer_key=False,
    )
    second = await journal.measured(
        tenant,
        CALLER_A,
        DECISION_CLASS,
        request_id,
        attempt=1,
        outcome="complete",
        model="m",
        provider="p",
        input_tokens=1,
        output_tokens=1,
        platform_only=True,
        hourly_internal=False,
        customer_key=False,
    )
    assert second == first

@pytest.mark.asyncio
@pytest.mark.parametrize("caller,decision_class", [
    ("conductor", "decision.model_selection"),
    ("pricing", "decision.pricing_advice"),
])
async def test_additional_decision_classes(decision_engine, caller, decision_class):
    _, dsn = decision_engine
    journal = PostgresDecisionJournal(dsn)
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    key = tenant, caller, decision_class, request_id
    args = dict(input_fingerprint="c" * 64, subject={"tenant_id": str(tenant)})
    assert (await journal.prepare(*key, **args))["stage"] == "prepared"
    await journal.finish(*key, status="no_model", reason=None, attempts=0, model_used=None,
                         usage={"input_tokens": 0, "output_tokens": 0})
    replay = await journal.prepare(*key, **args)
    assert replay["stage"] == "complete" and replay["status"] == "no_model"
    assert "result" not in replay


def test_task_issuer_and_reader_are_separate(decision_engine, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import ai_data

    engine, _ = decision_engine
    app = FastAPI()
    app.include_router(ai_data.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    tenant, task, user = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    issuer = hashlib.sha256(b"synthetic-issuer").hexdigest()
    reader = hashlib.sha256(b"synthetic-reader").hexdigest()
    monkeypatch.setenv(ai_data.AI_TASK_ISSUER, issuer)
    monkeypatch.setenv(ai_data.AI, reader)
    path = f"/hypermesh/internal/ai/{tenant}/decision-tasks/{task}"
    binding = dict(caller="conductor", billing="token", user_id=str(user), organization_id=None,
                   allowed_models=["a"], capable_models=[], performance_pin="a",
                   expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat())
    lookup = {"caller": "conductor"}
    with TestClient(app) as client:
        client.headers["X-Tenant-ID"] = str(tenant)
        client.headers["Authorization"] = "Bearer " + reader
        assert client.put(path, json=binding).status_code == 403
        assert client.post(path, json=lookup).status_code == 404
        client.headers["Authorization"] = "Bearer " + issuer
        assert client.post(path, json=lookup).status_code == 403
        assert client.put(path, json=dict(binding, user_id=None)).status_code == 422
        assert client.put(path, json=binding).status_code == 200
        assert client.put(path, json=binding).status_code == 200
        assert client.put(path, json=dict(binding, billing="platform")).status_code == 409
        client.headers["Authorization"] = "Bearer " + reader
        assert client.post(path, json={"caller": "pricing"}).status_code == 404
        assert client.post(path, json=lookup).json() == {
            k: v for k, v in binding.items() if k not in ("caller", "expires_at")
        }
        other = str(uuid.uuid4())
        client.headers["X-Tenant-ID"] = other
        assert client.post(path.replace(str(tenant), other), json=lookup).status_code == 404


@pytest.mark.asyncio
async def test_unknown_or_expired_task_never_admitted(decision_engine, monkeypatch):
    from sqlalchemy import text

    engine, dsn = decision_engine
    monkeypatch.setenv("AI_REVIEW_MODEL_COSTS_JSON", json.dumps({"default": {"input_per_million": "1"}}))
    journal = PostgresDecisionJournal(dsn)
    tenant, task, user, request = (uuid.uuid4() for _ in range(4))
    subject = {"tenant_id": str(tenant), "task_id": str(task), "user_id": str(uuid.uuid4())}
    with pytest.raises(ReviewError, match="not_found"):
        await _prepare(journal, tenant, request, subject=subject)
    _issue(engine, tenant, task, user, "hourly")
    await _prepare(journal, tenant, request, subject=subject)
    key = tenant, CALLER_A, DECISION_CLASS, request
    with pytest.raises(ReviewError, match="invalid_request"):
        await journal.begin_attempt(*key, attempt=1, platform_only=False)
    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :t, true)"), {"t": str(tenant)})
        assert db.scalar(text("SELECT state->'subject'->>'user_id' FROM ai_decision_requests")) == str(user)
        db.execute(text("UPDATE ai_decision_tasks SET expires_at=now()-interval '1 minute'"))
    with pytest.raises(ReviewError, match="not_found"):
        await journal.begin_attempt(*key, attempt=1, platform_only=False, hourly_internal=True)
    assert (await journal.read(*key))["attempts_started"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("other_mode", ["platform_only", "customer_key", "token", "hourly_internal"])
async def test_hourly_cost_uses_only_hourly_attempts(decision_engine, monkeypatch, other_mode):
    from sqlalchemy import text

    engine, dsn = decision_engine
    monkeypatch.setenv(
        "AI_REVIEW_MODEL_COSTS_JSON",
        json.dumps({"default": {"input_per_million": "1", "output_per_million": "0"}}),
    )
    tenant, request_id = uuid.uuid4(), uuid.uuid4()
    key = (tenant, CALLER_A, DECISION_CLASS, request_id)
    journal = PostgresDecisionJournal(dsn)
    await _prepare(journal, tenant, request_id, subject={"tenant_id": str(tenant), "user_id": str(uuid.uuid4())})
    for attempt, mode, tokens in ((1, other_mode, 300_000), (2, "hourly_internal", 100_000)):
        flags = {name: mode == name for name in ("platform_only", "customer_key", "hourly_internal")}
        await journal.begin_attempt(*key, attempt=attempt, **flags)
        await journal.measured(
            *key, attempt=attempt, outcome="complete", model="m", provider="p",
            input_tokens=tokens, output_tokens=0, **flags,
        )
    await journal.finish(
        *key, status="decided", reason=None, attempts=2, model_used="m",
        usage={"input_tokens": 400_000, "output_tokens": 0},
    )
    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :t, true)"), {"t": str(tenant)})
        summary = db.execute(text(
            "SELECT hourly_internal, platform_only, customer_key, cost_usd FROM plane_ai_decision_usage"
        )).one()
    assert summary.hourly_internal
    assert summary.platform_only == (other_mode == "platform_only")
    assert summary.customer_key == (other_mode == "customer_key")
    assert summary.cost_usd == Decimal("0.1" if other_mode == "platform_only" else "0.4")
    assert await journal.hourly_cost_usd(*key) == Decimal("0.4" if other_mode == "hourly_internal" else "0.1")
    assert await journal.hourly_cost_usd(uuid.uuid4(), *key[1:]) == 0
    assert await journal.hourly_cost_usd(tenant, CALLER_B, DECISION_CLASS, request_id) == 0
    assert await journal.hourly_cost_usd(tenant, CALLER_A, DECISION_CLASS, uuid.uuid4()) == 0
