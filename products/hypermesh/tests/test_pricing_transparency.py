"""EXAMPLE pricing fixtures; public schema, isolation, and unavailable-state checks."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import uuid

import httpx
import pytest

from hypermesh_service.domain.models import (
    PricingAlert, PricingAlertKind, PricingAlertState, PricingBoost, PricingPool,
    PricingPoolKind, PricingPoolPrice, PricingRound, PricingRoundType,
)
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.pricing_client import PricingEngineClient, PricingEngineError
from hypermesh_service.pricing_transparency import PUBLIC_PRICING_PATH, public_pool_flags
from hypermesh_service.seed import (MARKETPLACE_TENANT_ID)
from hypermesh_service.store import HypermeshStore, new_seeded_store

NOW = datetime(2026, 9, 29, 12, tzinfo=UTC)
POOL = "agx-large@default"
RULES = {"version": "EXAMPLE-active", "active": True, "public_summary": ["EXAMPLE rules"]}


def pool(store, tenant=MARKETPLACE_TENANT_ID, class_id="agx-large"):
    row = PricingPool(pool_id=class_id + "@default", tenant_id=tenant,
                      class_id=class_id, kind=PricingPoolKind.P1, created_at=NOW)
    store.save_pricing_pool(row)
    return row.pool_id


def price(store, *, round_id="example-1", start=NOW, degraded=False,
          tenant=MARKETPLACE_TENANT_ID, pool_id=POOL,
          round_type=PricingRoundType.REALTIME):
    store.insert_pricing_round(PricingRound(
        round_id=round_id, tenant_id=tenant, round_start=start, round_type=round_type,
        ruleset_version="EXAMPLE-round", engine_version="EXAMPLE",
        degraded=degraded, request_hash="ab" * 32, idempotency_key=round_id,
        lottery_seed_commit="cd" * 32, lottery_seed=None, created_at=start,
    ))
    store.save_pool_price(PricingPoolPrice(
        round_id=round_id, pool_id=pool_id, tenant_id=tenant, base_cents=100,
        next_base_cents=100, floor_cents=100, reserve_cents=100, cap_cents=300,
        utilization=Decimal("0.5"), demand_hours=Decimal("1"),
        supply_hours=Decimal("2"), supply_clamped=False, reserve_source="floor",
        rationed=False, boost_active=False, boost_multiple=Decimal("1"),
        at_cap=False, at_floor=True, scarce=False, org_cap_applied=False,
        degraded=degraded, ruleset_version="EXAMPLE-round", boost=PricingBoost(),
        next_ema_cents=100, trailing_state={"secret": "not-public"},
    ))


def engine(payload=RULES, status=200):
    return PricingEngineClient(
        "http://pricing.test", token="must-not-leave",
        transport=httpx.MockTransport(lambda request: httpx.Response(status, json=payload)),
    )


@pytest.mark.asyncio
async def test_public_contract_ignores_tenant_and_strips_extra_fields(app, http_client):
    store = app.state.hm_store
    pool(store)
    started = datetime.now(UTC) - timedelta(minutes=30)
    price(store, start=started)
    other = uuid.uuid4()
    pool(store, tenant=other)
    price(store, tenant=other, round_id="other", start=NOW + timedelta(minutes=1))
    app.state.pricing_client = engine(RULES | {"parameters": ["private"], "token": "secret"})
    response = await http_client.get(PUBLIC_PRICING_PATH, headers={"X-Tenant-ID": str(other)})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ruleset"] == RULES
    assert body["pools"] == [{
        "pool_id": POOL, "ruleset_version": "EXAMPLE-round",
        "round_start": started.isoformat().replace("+00:00", "Z"),
        "at_floor": True, "at_cap": False, "boost_active": False, "degraded": False,
    }]
    assert response.headers["cache-control"] == "private, no-store"
    assert app.openapi()["paths"][PUBLIC_PRICING_PATH]["get"]["security"] == []
    assert (await http_client.post(PUBLIC_PRICING_PATH)).status_code == 405


def test_unpriced_public_pools_are_unknown_and_private_classes_are_hidden():
    store = new_seeded_store(MemoryPersistSession())
    pool(store)
    cls = store.classes_for(MARKETPLACE_TENANT_ID)["agx-large"]
    store.classes_for(MARKETPLACE_TENANT_ID)["example-private"] = cls.model_copy(
        update={"id": "example-private", "public_sku": False})
    pool(store, class_id="example-private")
    rows = public_pool_flags(store, now=NOW)
    assert len(rows) == 1
    assert rows[0].pool_id == POOL
    assert all(value is None for key, value in rows[0].model_dump().items() if key != "pool_id")


def test_latest_realtime_degraded_round_is_not_hidden_by_old_healthy_quote():
    persist = MemoryPersistSession()
    writer = new_seeded_store(persist)
    reader = HypermeshStore(persist)
    pool(writer)
    price(writer, start=NOW - timedelta(minutes=30))
    price(writer, round_id="degraded", start=NOW - timedelta(minutes=15), degraded=True)
    price(writer, round_id="day-ahead", round_type=PricingRoundType.DAY_AHEAD)
    price(writer, round_id="future", start=NOW + timedelta(minutes=15))
    row = public_pool_flags(reader, now=NOW)[0]
    assert row.degraded is True
    assert row.round_start == NOW - timedelta(minutes=15)


def test_open_engine_alert_marks_last_quote_degraded_and_resolution_clears_it():
    store = new_seeded_store(MemoryPersistSession())
    pool(store)
    price(store)
    alert = PricingAlert(
        id=uuid.uuid4(), tenant_id=MARKETPLACE_TENANT_ID, pool_id=POOL,
        kind=PricingAlertKind.ENGINE_UNREACHABLE, state=PricingAlertState.OPEN,
        first_seen=NOW, last_seen=NOW, detail="private diagnostics",
    )
    store.save_pricing_alert(alert)
    assert public_pool_flags(store, now=NOW)[0].degraded is True
    store.save_pricing_alert(alert.model_copy(update={"state": PricingAlertState.RESOLVED}))
    assert public_pool_flags(store, now=NOW)[0].degraded is False


@pytest.mark.parametrize("payload", [[], {}, RULES | {"active": False},
                                     RULES | {"version": ""}, RULES | {"public_summary": [123]}])
@pytest.mark.asyncio
async def test_invalid_upstream_fails_closed(app, http_client, payload):
    app.state.pricing_client = engine(payload)
    response = await http_client.get(PUBLIC_PRICING_PATH)
    assert response.status_code == 503
    assert response.json() == {"detail": "Pricing transparency unavailable"}


@pytest.mark.parametrize("status", [302, 401, 404, 429, 500, 503])
@pytest.mark.asyncio
async def test_upstream_failure_is_sanitized(app, http_client, status):
    app.state.pricing_client = engine({"secret": "do not echo"}, status)
    response = await http_client.get(PUBLIC_PRICING_PATH)
    assert response.status_code == 503
    assert "secret" not in response.text


@pytest.mark.asyncio
async def test_public_engine_get_needs_no_secret_and_sends_no_bearer():
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=RULES)
    client = PricingEngineClient("http://pricing.test", token="",
                                 transport=httpx.MockTransport(handler))
    assert await client.active_ruleset() == RULES
    assert seen[0].method == "GET"
    assert seen[0].url.path == "/v1/rulesets/active"
    assert "authorization" not in seen[0].headers
    assert "idempotency-key" not in seen[0].headers


@pytest.mark.asyncio
async def test_timeout_is_not_retried_and_is_a_typed_error():
    calls = []
    def handler(request):
        calls.append(request)
        raise httpx.ReadTimeout("sensitive upstream detail")
    client = PricingEngineClient("http://pricing.test", token="",
                                 transport=httpx.MockTransport(handler))
    with pytest.raises(PricingEngineError, match="pricing rules unavailable"):
        await client.active_ruleset()
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_missing_pricing_url_is_unavailable(app, http_client):
    app.state.pricing_client = PricingEngineClient("", token="")
    response = await http_client.get(PUBLIC_PRICING_PATH)
    assert response.status_code == 503


@pytest.mark.asyncio
async def test_db_middleware_binds_public_read_to_marketplace(monkeypatch):
    from fastapi import FastAPI
    from starlette.requests import Request
    from starlette.responses import Response
    from hypermesh_service import middleware

    tenants = []
    class Session:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def commit(self):
            pass
    async def set_tenant(session, tenant):
        tenants.append(tenant)
    app = FastAPI()
    app.state.request_session_maker = Session
    monkeypatch.setattr(middleware, "get_session_maker", lambda: pytest.fail("nested pool used by middleware"))
    monkeypatch.setattr(middleware, "set_db_session", lambda session: None)
    monkeypatch.setattr(middleware, "reset_db_session", lambda token: None)
    monkeypatch.setattr(middleware, "set_current_tenant_id_guc", set_tenant)
    def forbidden(request):
        raise AssertionError("caller credential must not choose public pricing tenant")
    monkeypatch.setattr(middleware, "rls_tenant_id", forbidden)
    request = Request({"app": app, "type": "http", "method": "GET", "path": PUBLIC_PRICING_PATH,
                       "headers": [(b"x-tenant-id", str(uuid.uuid4()).encode())]})
    async def next_handler(request):
        assert request.state.tenant_id == MARKETPLACE_TENANT_ID
        return Response()
    await middleware.HypermeshServiceDbMiddleware(lambda *args: None).dispatch(request, next_handler)
    assert tenants == [None, MARKETPLACE_TENANT_ID]


@pytest.mark.asyncio
async def test_database_read_failure_cannot_look_like_healthy_pools(app, http_client, monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError
    app.state.pricing_client = engine()
    def fail(table, tenant, *, strict=False):
        assert strict is True
        raise SQLAlchemyError("private database diagnostics")
    monkeypatch.setattr(app.state.hm_store._persist, "load_rows", fail)
    response = await http_client.get(PUBLIC_PRICING_PATH)
    assert response.status_code == 503
    assert response.json() == {"detail": "Pricing transparency unavailable"}


def test_sql_strict_read_preserves_errors_but_legacy_read_keeps_empty_fallback():
    from sqlalchemy.exc import SQLAlchemyError
    from hypermesh_service.persist import SqlPersistSession
    class Session:
        def __enter__(self):
            self.calls = 0
            return self
        def __exit__(self, *args):
            pass
        def execute(self, *args):
            self.calls += 1
            if self.calls == 2:
                raise SQLAlchemyError("read failed")
    persist = SqlPersistSession(Session)
    assert persist.load_rows("pricing_alerts", MARKETPLACE_TENANT_ID) == {}
    with pytest.raises(SQLAlchemyError):
        persist.load_rows("pricing_alerts", MARKETPLACE_TENANT_ID, strict=True)


def test_class_visibility_uses_existing_legacy_row_normalization():
    persist = MemoryPersistSession()
    store = new_seeded_store(persist)
    pool(store)
    payload = persist.load_rows("classes", MARKETPLACE_TENANT_ID)["agx-large"]
    # Legacy throughput values are ignored by the established class decoder.
    payload["tokens_per_sec"] = 123
    persist.upsert("classes", MARKETPLACE_TENANT_ID, "agx-large", payload)
    assert public_pool_flags(store, now=NOW)[0].pool_id == POOL
