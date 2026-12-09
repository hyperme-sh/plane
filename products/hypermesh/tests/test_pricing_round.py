"""Pricing round job: idempotent persist, degraded hold, config flag, one Alembic head."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib.util
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from jsonschema import Draft202012Validator

import pytest
from asgi_lifespan import LifespanManager

from hypermesh_service.domain.models import (
    PricingAlertKind,
    PricingAlertState,
    PricingBoost,
    PricingCostInput,
    PricingFill,
    PricingOrder,
    PricingOrderStatus,
    PricingPool,
    PricingPoolKind,
    PricingPoolPrice,
    PricingRound,
    PricingRoundType,
    PricingRung,
    pricing_pool_id,
)
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.pricing_client import PricingEngineError
from hypermesh_service.pricing_config import (
    pricing_round_interval_s,
    pricing_rounds_enabled,
    pricing_service_url,
)
from hypermesh_service.pricing_round import (
    derive_lottery,
    latest_pool_prices,
    lottery_seed_for_round,
    pricing_fill_id,
    pricing_round_tick,
    run_pricing_round,
)
from hypermesh_service.seed import (MARKETPLACE_TENANT_ID)
from hypermesh_service.store import HypermeshStore

_REPO = Path(__file__).resolve().parents[3]
_NOW = datetime(2026, 9, 25, 15, 7, tzinfo=UTC)
_PRIOR = datetime(2026, 9, 25, 14, 0, tzinfo=UTC)
_POOL = pricing_pool_id("agx-large")
_HASH = "cd" * 32
_PRIOR_HASH = "ab" * 32
_COMMIT = "ef" * 32


class FakeEngine:
    def __init__(self, realtime: dict | None = None, error: Exception | None = None) -> None:
        self.calls: list[dict] = []
        self.realtime = realtime
        self.error = error
        self.entered = asyncio.Event()
        self.gate: asyncio.Event | None = None
        self.floor = {
            "floor_usd": "1.25",
            "floor_cents": 125,
            "reserve_cents": 140,
            "request_hash": "11" * 32,
        }

    def deadline(self) -> float:
        return 10**9

    async def post_json(self, path, body, *, idempotency_key, deadline):
        self.calls.append({"path": path, "body": body, "key": idempotency_key})
        await asyncio.sleep(0)
        if path.endswith("/floors"):
            return self.floor
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        return self.realtime


def _store() -> HypermeshStore:
    return HypermeshStore(MemoryPersistSession())


def _seed(store: HypermeshStore, *, base_cents: int = 42, next_base_cents: int = 43) -> None:
    tenant = MARKETPLACE_TENANT_ID
    store.save_pricing_pool(
        PricingPool(
            pool_id=_POOL,
            tenant_id=tenant,
            class_id="agx-large",
            region="default",
            kind=PricingPoolKind.P1,
            created_at=_PRIOR,
        )
    )
    store.insert_pricing_round(
        PricingRound(
            round_id="rt-prior",
            tenant_id=tenant,
            round_start=_PRIOR,
            round_type=PricingRoundType.REALTIME,
            ruleset_version="2026-09-25.2",
            engine_version="0.1.1",
            degraded=False,
            request_hash=_PRIOR_HASH,
            idempotency_key="prior-key",
            lottery_seed_commit=_COMMIT,
            lottery_seed=None,
            created_at=_PRIOR,
        )
    )
    store.save_pool_price(
        PricingPoolPrice(
            round_id="rt-prior",
            pool_id=_POOL,
            tenant_id=tenant,
            base_cents=base_cents,
            next_base_cents=next_base_cents,
            floor_cents=30,
            reserve_cents=36,
            cap_cents=108,
            utilization=Decimal("0.40"),
            demand_hours=Decimal("1"),
            supply_hours=Decimal("1"),
            supply_clamped=False,
            reserve_source="floor",
            rationed=False,
            boost_active=False,
            boost_multiple=Decimal("1"),
            at_cap=False,
            at_floor=False,
            scarce=False,
            org_cap_applied=False,
            degraded=False,
            ruleset_version="2026-09-25.2",
            boost=PricingBoost(applied="1", direction=0, prev_trail=None),
            next_ema_cents=40,
            trailing_state={"trailing_util_24h": "0.40"},
        )
    )
    store.save_pricing_order(
        PricingOrder(
            order_id="ord-1",
            tenant_id=tenant,
            org_id="org-renter",
            pool_id=_POOL,
            rungs=[PricingRung(pool_id=_POOL, max_cents=200)],
            tip_cents=0,
            hours=Decimal("2"),
            pain=None,
            status=PricingOrderStatus.OPEN,
            prepay_ref=None,
            created_at=_PRIOR,
        )
    )
    store.save_pricing_cost_input(
        PricingCostInput(
            id=uuid.UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc"),
            tenant_id=tenant,
            device_id=None,
            class_id="agx-large",
            capex_cents=250_000,
            loaded_kw=Decimal("0.060"),
            tariff_cents_per_kwh=18,
            overhead=Decimal("0.15"),
            residual=Decimal("0.20"),
            host_margin=Decimal("0.10"),
            processor_pct=Decimal("2.9"),
            processor_fixed_cents=30,
            expected_hours_per_txn=Decimal("4"),
            source="host",
            effective_from=_PRIOR,
        )
    )


def _good_response() -> dict:
    return {
        "engine_version": "0.1.1",
        "ruleset_version": "2026-09-25.2",
        "request_hash": _HASH,
        "price_lock_hours_max": 24,
        "pools": [
            {
                "pool_id": _POOL,
                "base_cents": 80,
                "next_base_cents": 82,
                "reserve_cents": 140,
                "cap_cents": 420,
                "utilization": "0.50",
                "demand_hours": "2",
                "supply_hours": "0",
                "supply_clamped": False,
                "reserve_source": "floor",
                "rationed": False,
                "boost_active": False,
                "boost_multiple": "1",
                "at_cap": False,
                "at_floor": False,
                "scarce": False,
                "org_cap_applied": False,
                "degraded": False,
                "ruleset_version": "2026-09-25.2",
                "boost": {"applied": "1", "direction": 0, "prev_trail": "0.40"},
                "next_ema_cents": 70,
            }
        ],
        "fills": [
            {
                "order_id": "ord-1",
                "org_id": "org-renter",
                "pool_id": _POOL,
                "rung_index": 0,
                "hours": "2",
                "pay_cents": 80,
                "tip_cents": 0,
                "tip_total_cents": 0,
                "total_cents": 160,
                "price_lock_hours": "2",
            }
        ],
        "unfilled": [],
        "pain_by_order": {},
    }


def _round_id() -> str:
    return f"rt-{MARKETPLACE_TENANT_ID}-20260925T150000Z"


@pytest.mark.asyncio
async def test_round_persists_once_and_stamps_versions(monkeypatch) -> None:
    monkeypatch.setenv("HYPERMESH_PRICING_ROUND_INTERVAL_S", "900")
    store = _store()
    _seed(store)
    engine = FakeEngine(_good_response())
    first = await run_pricing_round(store, engine, MARKETPLACE_TENANT_ID, now=_NOW)
    assert first.noop is False
    assert first.published_pools == [_POOL]
    second = await run_pricing_round(store, engine, MARKETPLACE_TENANT_ID, now=_NOW)
    assert second.noop is True
    realtime = [call for call in engine.calls if call["path"].endswith("/realtime")]
    assert len(realtime) == 1
    body = realtime[0]["body"]
    assert "tokens_per_sec" not in body
    assert body["ruleset_version"] == "2026-09-25.2"
    assert body["pools"][0]["take"] == "0.08"
    assert body["pools"][0]["prev_base_cents"] == 43
    assert body["orders"][0]["hours"] == "2"
    order = store.pricing_orders_for(MARKETPLACE_TENANT_ID)["ord-1"]
    assert order.status is PricingOrderStatus.FILLED
    floor = [call for call in engine.calls if call["path"].endswith("/floors")]
    assert floor[0]["body"]["tariff_per_kwh"] == "0.18"
    assert floor[0]["body"]["capex"] == "2500"
    assert floor[0]["body"]["processor_pct"] == "0.029"
    assert "input_tokens_per_second" not in floor[0]["body"]

    stored = store.pricing_round(_round_id())
    assert stored is not None
    assert stored.ruleset_version == "2026-09-25.2"
    assert stored.engine_version == "0.1.1"
    assert stored.request_hash == _HASH
    assert stored.degraded is False
    assert stored.lottery_seed is not None
    price = store.pool_price(MARKETPLACE_TENANT_ID, _round_id(), _POOL)
    assert price is not None
    assert price.base_cents == 80
    assert price.next_base_cents == 82
    assert price.ruleset_version == "2026-09-25.2"
    fills = store.fills_for_round(MARKETPLACE_TENANT_ID, _round_id())
    assert len(fills) == 1
    assert fills[0].pay_cents == 80
    assert fills[0].engine_version == "0.1.1"
    published = latest_pool_prices(store, MARKETPLACE_TENANT_ID)
    assert published[0].base_cents == 80
    assert published[0].engine_version == "0.1.1"
    assert len(store.pricing_rounds_for(MARKETPLACE_TENANT_ID)) == 2


@pytest.mark.asyncio
async def test_engine_failure_keeps_the_last_good_price(monkeypatch) -> None:
    monkeypatch.setenv("HYPERMESH_PRICING_ROUND_INTERVAL_S", "900")
    store = _store()
    _seed(store)
    engine = FakeEngine(error=PricingEngineError("pricing engine timed out", attempts=3))
    outcome = await run_pricing_round(store, engine, MARKETPLACE_TENANT_ID, now=_NOW)
    assert outcome.published_pools == []
    assert outcome.alerts == 1
    assert store.pricing_round(_round_id()) is None
    assert latest_pool_prices(store, MARKETPLACE_TENANT_ID)[0].base_cents == 42
    alerts = list(store.pricing_alerts_for(MARKETPLACE_TENANT_ID).values())
    assert len(alerts) == 1
    assert alerts[0].kind is PricingAlertKind.ENGINE_UNREACHABLE
    assert alerts[0].pool_id == _POOL
    assert alerts[0].state is PricingAlertState.OPEN
    assert store.pool_price(MARKETPLACE_TENANT_ID, "rt-prior", _POOL).base_cents == 42


@pytest.mark.asyncio
async def test_degraded_output_does_not_publish_a_new_price(monkeypatch) -> None:
    monkeypatch.setenv("HYPERMESH_PRICING_ROUND_INTERVAL_S", "900")
    response = _good_response()
    response["pools"][0]["degraded"] = True
    response["pools"][0]["base_cents"] = 999
    response["pools"][0]["next_base_cents"] = 999
    store = _store()
    _seed(store)
    engine = FakeEngine(response)
    outcome = await run_pricing_round(store, engine, MARKETPLACE_TENANT_ID, now=_NOW)
    assert outcome.published_pools == []
    assert outcome.alerts == 1
    published = latest_pool_prices(store, MARKETPLACE_TENANT_ID)
    assert [row.base_cents for row in published] == [42]
    prices = list(store.pricing_pool_prices_for(MARKETPLACE_TENANT_ID).values())
    assert all(row.base_cents != 999 for row in prices)
    assert all(row.base_cents > 0 for row in prices)
    alert = next(iter(store.pricing_alerts_for(MARKETPLACE_TENANT_ID).values()))
    assert alert.kind is PricingAlertKind.DEGRADED_ROUNDS
    assert alert.pool_id == _POOL
    stored = store.pricing_round(_round_id())
    assert stored is not None
    assert stored.degraded is True
    assert stored.lottery_seed is None
    assert store.fills_for_round(MARKETPLACE_TENANT_ID, _round_id()) == []
    assert store.pricing_orders_for(MARKETPLACE_TENANT_ID)["ord-1"].status is PricingOrderStatus.OPEN


@pytest.mark.asyncio
async def test_zero_price_is_not_published(monkeypatch) -> None:
    monkeypatch.setenv("HYPERMESH_PRICING_ROUND_INTERVAL_S", "900")
    response = _good_response()
    response["pools"][0]["base_cents"] = 0
    response["pools"][0]["next_base_cents"] = 0
    response["fills"] = []
    store = _store()
    _seed(store)
    await run_pricing_round(store, FakeEngine(response), MARKETPLACE_TENANT_ID, now=_NOW)
    assert latest_pool_prices(store, MARKETPLACE_TENANT_ID)[0].base_cents == 42
    assert all(
        row.base_cents > 0
        for row in store.pricing_pool_prices_for(MARKETPLACE_TENANT_ID).values()
    )
    alert = next(iter(store.pricing_alerts_for(MARKETPLACE_TENANT_ID).values()))
    assert alert.pool_id == _POOL
    assert alert.state is PricingAlertState.OPEN


def test_rounds_default_off_in_production_and_on_in_test(monkeypatch) -> None:
    monkeypatch.delenv("HYPERMESH_PRICING_ROUNDS_ENABLED", raising=False)
    monkeypatch.setenv("FASTAPI_ENV", "production")
    assert pricing_rounds_enabled() is False
    monkeypatch.setenv("FASTAPI_ENV", "test")
    assert pricing_rounds_enabled() is True
    monkeypatch.setenv("FASTAPI_ENV", "development")
    assert pricing_rounds_enabled() is False
    monkeypatch.setenv("HYPERMESH_PRICING_ROUNDS_ENABLED", "1")
    monkeypatch.setenv("FASTAPI_ENV", "production")
    assert pricing_rounds_enabled() is True
    monkeypatch.setenv("HYPERMESH_PRICING_ROUNDS_ENABLED", "0")
    monkeypatch.setenv("FASTAPI_ENV", "test")
    assert pricing_rounds_enabled() is False
    monkeypatch.setenv("HYPERMESH_PRICING_ROUNDS_ENABLED", "")
    monkeypatch.setenv("FASTAPI_ENV", "test")
    assert pricing_rounds_enabled() is True


def test_interval_defaults_to_fifteen_minutes(monkeypatch) -> None:
    monkeypatch.delenv("HYPERMESH_PRICING_ROUND_INTERVAL_S", raising=False)
    assert pricing_round_interval_s() == 900
    monkeypatch.setenv("HYPERMESH_PRICING_ROUND_INTERVAL_S", "nope")
    assert pricing_round_interval_s() == 900
    monkeypatch.setenv("HYPERMESH_PRICING_ROUND_INTERVAL_S", "0")
    assert pricing_round_interval_s() == 900
    monkeypatch.setenv("HYPERMESH_PRICING_ROUND_INTERVAL_S", "60")
    assert pricing_round_interval_s() == 60


@pytest.mark.asyncio
async def test_disabled_tick_does_not_call_the_engine(monkeypatch) -> None:
    monkeypatch.setenv("FASTAPI_ENV", "production")
    monkeypatch.delenv("HYPERMESH_PRICING_ROUNDS_ENABLED", raising=False)
    monkeypatch.setenv("HYPERMESH_PRICING_ROUND_INTERVAL_S", "900")
    store = _store()
    _seed(store)
    engine = FakeEngine(_good_response())
    assert await pricing_round_tick(store, engine, now=_NOW) == []
    assert engine.calls == []


@pytest.mark.asyncio
async def test_test_environment_tick_calls_the_engine(monkeypatch) -> None:
    monkeypatch.setenv("FASTAPI_ENV", "test")
    monkeypatch.delenv("HYPERMESH_PRICING_ROUNDS_ENABLED", raising=False)
    monkeypatch.setenv("HYPERMESH_PRICING_ROUND_INTERVAL_S", "900")
    store = _store()
    _seed(store)
    engine = FakeEngine(_good_response())
    outcome = await pricing_round_tick(store, engine, now=_NOW)
    assert outcome[0].published_pools == [_POOL]
    assert any(call["path"].endswith("/realtime") for call in engine.calls)


@pytest.mark.asyncio
async def test_scheduler_follows_the_flag(monkeypatch) -> None:
    monkeypatch.setattr(
        "api.core.config.settings.database_url",
        "postgresql+asyncpg://x:x@localhost:1/x",
    )
    from hypermesh_service.app import create_app

    monkeypatch.setenv("FASTAPI_ENV", "production")
    monkeypatch.delenv("HYPERMESH_PRICING_ROUNDS_ENABLED", raising=False)
    app = create_app(enable_db_middleware=False, test_event_sink=[], pricing_client=FakeEngine(_good_response()))
    async with LifespanManager(app):
        assert app.state.pricing_round_task is None

    monkeypatch.setenv("FASTAPI_ENV", "test")
    monkeypatch.setenv("HYPERMESH_PRICING_ROUND_INTERVAL_S", "3600")
    monkeypatch.setenv("HYPERMESH_PRICING_URL", "http://pricing.test")
    monkeypatch.setenv("PRICING_SERVICE_TOKEN", "round-token")
    enabled = create_app(enable_db_middleware=False, test_event_sink=[], pricing_client=FakeEngine(_good_response()))
    async with LifespanManager(enabled):
        assert enabled.state.pricing_round_task is not None

    monkeypatch.setenv("HYPERMESH_PRICING_ROUNDS_ENABLED", "0")
    forced_off = create_app(enable_db_middleware=False, test_event_sink=[], pricing_client=FakeEngine())
    async with LifespanManager(forced_off):
        assert forced_off.state.pricing_round_task is None


@pytest.mark.asyncio
async def test_internal_pool_prices_require_the_internal_token(http_client, app) -> None:
    from api.core.config import settings
    from api.infrastructure.security.tenant_session_jwt import mint_tenant_session_jwt

    store = app.state.hm_store
    _seed(store)
    store.insert_pricing_round(
        PricingRound(
            round_id="rt-zero",
            tenant_id=MARKETPLACE_TENANT_ID,
            round_start=_NOW,
            round_type=PricingRoundType.REALTIME,
            ruleset_version="2026-09-25.2",
            engine_version="0.1.1",
            degraded=False,
            request_hash="12" * 32,
            idempotency_key="zero-key",
            lottery_seed_commit=_COMMIT,
            created_at=_NOW,
        )
    )
    store.save_pool_price(
        PricingPoolPrice(
            round_id="rt-zero",
            pool_id=_POOL,
            tenant_id=MARKETPLACE_TENANT_ID,
            base_cents=0,
            next_base_cents=0,
            floor_cents=None,
            reserve_cents=0,
            cap_cents=0,
            utilization=Decimal("0"),
            demand_hours=Decimal("0"),
            supply_hours=Decimal("0"),
            supply_clamped=False,
            reserve_source="none",
            rationed=False,
            boost_active=False,
            boost_multiple=Decimal("1"),
            at_cap=False,
            at_floor=True,
            scarce=False,
            org_cap_applied=False,
            degraded=False,
            ruleset_version="2026-09-25.2",
            boost=PricingBoost(applied="1", direction=0),
            next_ema_cents=0,
            trailing_state={},
        )
    )
    path = "/api/v1/hypermesh/internal/pool-prices"
    missing = await http_client.get(path)
    assert missing.status_code == 401
    token = mint_tenant_session_jwt(
        claims={"sub": "11111111-1111-1111-1111-111111111111", "realm_access": {"roles": ["renter"]}},
        tenant_id=MARKETPLACE_TENANT_ID,
        extra_roles=["renter"],
    )
    jwt = await http_client.get(
        path,
        headers={
            "X-Tenant-ID": str(MARKETPLACE_TENANT_ID),
            "Authorization": f"Bearer {token}",
        },
    )
    assert jwt.status_code == 401
    allowed = await http_client.get(
        path,
        headers={
            "X-Tenant-ID": str(MARKETPLACE_TENANT_ID),
            "X-Internal-Token": settings.hypermesh_internal_token,
        },
    )
    assert allowed.status_code == 200, allowed.text
    body = allowed.json()
    assert len(body) == 1
    assert body[0]["base_cents"] == 42
    assert body[0]["next_base_cents"] == 43
    assert body[0]["degraded"] is False


_OTHER_TENANT = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")


def _publish_quote(store: HypermeshStore, tenant_id: uuid.UUID, *, base_cents: int, round_id: str) -> None:
    store.save_pricing_pool(
        PricingPool(
            pool_id=_POOL,
            tenant_id=tenant_id,
            class_id="agx-large",
            region="default",
            kind=PricingPoolKind.P1,
            created_at=_PRIOR,
        )
    )
    store.insert_pricing_round(
        PricingRound(
            round_id=round_id,
            tenant_id=tenant_id,
            round_start=_PRIOR,
            round_type=PricingRoundType.REALTIME,
            ruleset_version="2026-09-25.2",
            engine_version="0.1.1",
            degraded=False,
            request_hash=_PRIOR_HASH,
            idempotency_key=f"prior-{round_id}",
            lottery_seed_commit=_COMMIT,
            lottery_seed=None,
            created_at=_PRIOR,
        )
    )
    store.save_pool_price(
        PricingPoolPrice(
            round_id=round_id,
            pool_id=_POOL,
            tenant_id=tenant_id,
            base_cents=base_cents,
            next_base_cents=base_cents + 1,
            floor_cents=30,
            reserve_cents=36,
            cap_cents=108,
            utilization=Decimal("0.40"),
            demand_hours=Decimal("1"),
            supply_hours=Decimal("1"),
            supply_clamped=False,
            reserve_source="floor",
            rationed=False,
            boost_active=False,
            boost_multiple=Decimal("1"),
            at_cap=False,
            at_floor=False,
            scarce=False,
            org_cap_applied=False,
            degraded=False,
            ruleset_version="2026-09-25.2",
            boost=PricingBoost(applied="1", direction=0, prev_trail=None),
            next_ema_cents=40,
            trailing_state={"trailing_util_24h": "0.40"},
        )
    )


@pytest.mark.asyncio
async def test_internal_pool_prices_are_tenant_scoped(http_client, app) -> None:
    from api.core.config import settings

    store = app.state.hm_store
    _publish_quote(store, MARKETPLACE_TENANT_ID, base_cents=42, round_id="rt-own")
    _publish_quote(store, _OTHER_TENANT, base_cents=77, round_id="rt-other")
    path = "/api/v1/hypermesh/internal/pool-prices"
    other = await http_client.get(
        path,
        headers={
            "X-Tenant-ID": str(_OTHER_TENANT),
            "X-Internal-Token": settings.hypermesh_internal_token,
        },
    )
    assert other.status_code == 200, other.text
    assert [row["base_cents"] for row in other.json()] == [77]
    assert all(row["round_id"] == "rt-other" for row in other.json())
    own = await http_client.get(
        path,
        headers={
            "X-Tenant-ID": str(MARKETPLACE_TENANT_ID),
            "X-Internal-Token": settings.hypermesh_internal_token,
        },
    )
    assert own.status_code == 200
    assert [row["base_cents"] for row in own.json()] == [42]
    assert all(row["round_id"] == "rt-own" for row in own.json())


@pytest.mark.asyncio
async def test_enabled_rounds_without_url_or_token_do_not_start(monkeypatch, caplog) -> None:
    import logging

    monkeypatch.setattr(
        "api.core.config.settings.database_url",
        "postgresql+asyncpg://x:x@localhost:1/x",
    )
    from hypermesh_service.app import create_app

    monkeypatch.setenv("FASTAPI_ENV", "test")
    monkeypatch.delenv("HYPERMESH_PRICING_ROUNDS_ENABLED", raising=False)
    monkeypatch.delenv("HYPERMESH_PRICING_URL", raising=False)
    monkeypatch.setenv("HYPERMESH_PRICING_SERVICE_URL", "http://ignored-alias.example")
    monkeypatch.delenv("PRICING_SERVICE_TOKEN", raising=False)
    assert pricing_service_url() == ""
    app = create_app(enable_db_middleware=False, test_event_sink=[], pricing_client=FakeEngine(_good_response()))
    with caplog.at_level(logging.ERROR, logger="hypermesh_service.app"):
        async with LifespanManager(app):
            assert app.state.pricing_round_task is None
    assert "HYPERMESH_PRICING_URL" in caplog.text
    assert "PRICING_SERVICE_TOKEN" in caplog.text
    assert "not starting the pricing round timer" in caplog.text


@pytest.mark.asyncio
async def test_concurrent_rounds_persist_once(monkeypatch) -> None:
    monkeypatch.setenv("HYPERMESH_PRICING_ROUND_INTERVAL_S", "900")
    session = MemoryPersistSession()
    primary = HypermeshStore(session)
    _seed(primary)
    replica = HypermeshStore(session)
    engine = FakeEngine(_good_response())
    engine.gate = asyncio.Event()

    async def once(store: HypermeshStore):
        return await run_pricing_round(store, engine, MARKETPLACE_TENANT_ID, now=_NOW)

    first = asyncio.create_task(once(primary))
    await asyncio.wait_for(engine.entered.wait(), timeout=2)
    second = asyncio.create_task(once(replica))
    denied = await asyncio.wait_for(second, timeout=2)
    engine.gate.set()
    published = await asyncio.wait_for(first, timeout=2)
    outcomes = (published, denied)
    realtime = [call for call in engine.calls if call["path"].endswith("/realtime")]
    assert len(realtime) == 1
    assert sum(1 for outcome in outcomes if outcome.lock_denied) == 1
    assert denied.lock_denied is True
    assert published.published_pools == [_POOL]
    stored = [
        row
        for row in session.rows["pricing_rounds"][str(MARKETPLACE_TENANT_ID)].values()
        if row["round_id"] == _round_id()
    ]
    assert len(stored) == 1
    assert stored[0]["lottery_seed_commit"]
    prices = [
        row
        for row in session.rows["pricing_pool_prices"][str(MARKETPLACE_TENANT_ID)].values()
        if row["round_id"] == _round_id()
    ]
    assert len(prices) == 1
    assert prices[0]["base_cents"] == 80
    assert primary.pricing_round(_round_id()).lottery_seed_commit == stored[0]["lottery_seed_commit"]


def _prior_fill(store: HypermeshStore, hours: str = "1") -> None:
    store.save_pricing_fill(
        PricingFill(
            id=pricing_fill_id("rt-prior", "ord-1", _POOL, 0),
            tenant_id=MARKETPLACE_TENANT_ID,
            round_id="rt-prior",
            order_id="ord-1",
            pool_id=_POOL,
            org_id="org-renter",
            rung_index=0,
            hours=Decimal(hours),
            device_id=None,
            lease_id=None,
            pay_cents=40,
            total_cents=40,
            tip_cents=0,
            lock_until=_PRIOR + timedelta(hours=2),
            ruleset_version="2026-09-25.2",
            engine_version="0.1.1",
        )
    )


@pytest.mark.asyncio
async def test_order_body_sends_remaining_hours(monkeypatch) -> None:
    monkeypatch.setenv("HYPERMESH_PRICING_ROUND_INTERVAL_S", "900")
    store = _store()
    _seed(store)
    _prior_fill(store, "1")
    response = _good_response()
    response["fills"][0]["hours"] = "1"
    response["fills"][0]["total_cents"] = 80
    engine = FakeEngine(response)
    await run_pricing_round(store, engine, MARKETPLACE_TENANT_ID, now=_NOW)
    realtime = [call for call in engine.calls if call["path"].endswith("/realtime")]
    assert realtime[0]["body"]["orders"][0]["hours"] == "1"
    order = store.pricing_orders_for(MARKETPLACE_TENANT_ID)["ord-1"]
    assert order.status is PricingOrderStatus.FILLED
    saved = list(store.pricing_fills_for(MARKETPLACE_TENANT_ID).values())
    assert sum((row.hours for row in saved), Decimal(0)) == Decimal("2")
    this_round = store.fills_for_round(MARKETPLACE_TENANT_ID, _round_id())
    assert len(this_round) == 1
    assert this_round[0].hours == Decimal("1")


@pytest.mark.asyncio
async def test_partial_fill_then_next_round_does_not_refill(monkeypatch) -> None:
    monkeypatch.setenv("HYPERMESH_PRICING_ROUND_INTERVAL_S", "900")
    store = _store()
    _seed(store)
    first_body = _good_response()
    first_body["fills"][0]["hours"] = "1"
    first_body["fills"][0]["total_cents"] = 80
    engine = FakeEngine(first_body)
    await run_pricing_round(store, engine, MARKETPLACE_TENANT_ID, now=_NOW)
    assert store.pricing_orders_for(MARKETPLACE_TENANT_ID)["ord-1"].status is PricingOrderStatus.PARTIAL
    later = _NOW + timedelta(seconds=900)
    second_body = _good_response()
    second_body["request_hash"] = "34" * 32
    second_body["fills"][0]["hours"] = "1"
    second_body["fills"][0]["total_cents"] = 80
    engine.realtime = second_body
    await run_pricing_round(store, engine, MARKETPLACE_TENANT_ID, now=later)
    realtime = [call for call in engine.calls if call["path"].endswith("/realtime")]
    assert [call["body"]["orders"][0]["hours"] for call in realtime] == ["2", "1"]
    assert store.pricing_orders_for(MARKETPLACE_TENANT_ID)["ord-1"].status is PricingOrderStatus.FILLED
    saved = list(store.pricing_fills_for(MARKETPLACE_TENANT_ID).values())
    assert len(saved) == 2
    assert sum((row.hours for row in saved), Decimal(0)) == Decimal("2")
    await run_pricing_round(store, engine, MARKETPLACE_TENANT_ID, now=later)
    assert len(list(store.pricing_fills_for(MARKETPLACE_TENANT_ID).values())) == 2


_HELD = pricing_pool_id("agx-small")


@pytest.mark.asyncio
async def test_withheld_pool_fill_does_not_mark_the_order_filled(monkeypatch) -> None:
    monkeypatch.setenv("HYPERMESH_PRICING_ROUND_INTERVAL_S", "900")
    store = _store()
    _seed(store)
    tenant = MARKETPLACE_TENANT_ID
    store.save_pricing_pool(
        PricingPool(
            pool_id=_HELD,
            tenant_id=tenant,
            class_id="agx-small",
            region="default",
            kind=PricingPoolKind.P1,
            created_at=_PRIOR,
        )
    )
    prior = store.pool_price(tenant, "rt-prior", _POOL)
    assert prior is not None
    store.save_pool_price(prior.model_copy(update={"pool_id": _HELD, "base_cents": 50}))
    store.save_pricing_order(
        PricingOrder(
            order_id="ord-held",
            tenant_id=tenant,
            org_id="org-renter",
            pool_id=_HELD,
            rungs=[PricingRung(pool_id=_HELD, max_cents=200)],
            tip_cents=0,
            hours=Decimal("1"),
            pain=None,
            status=PricingOrderStatus.OPEN,
            prepay_ref=None,
            created_at=_PRIOR,
        )
    )
    response = _good_response()
    held_pool = dict(response["pools"][0])
    held_pool["pool_id"] = _HELD
    held_pool["degraded"] = True
    held_pool["base_cents"] = 999
    held_pool["next_base_cents"] = 999
    response["pools"].append(held_pool)
    response["fills"].append(
        {
            "order_id": "ord-held",
            "org_id": "org-renter",
            "pool_id": _HELD,
            "rung_index": 0,
            "hours": "1",
            "pay_cents": 50,
            "tip_cents": 0,
            "tip_total_cents": 0,
            "total_cents": 50,
            "price_lock_hours": "1",
        }
    )
    await run_pricing_round(store, FakeEngine(response), tenant, now=_NOW)
    fills = list(store.pricing_fills_for(tenant).values())
    assert [row.order_id for row in fills] == ["ord-1"]
    orders = store.pricing_orders_for(tenant)
    assert orders["ord-1"].status is PricingOrderStatus.FILLED
    assert orders["ord-held"].status is PricingOrderStatus.OPEN


@pytest.mark.asyncio
async def test_degraded_round_leaves_orders_open_for_the_next_bucket(monkeypatch) -> None:
    monkeypatch.setenv("HYPERMESH_PRICING_ROUND_INTERVAL_S", "900")
    store = _store()
    _seed(store)
    degraded = _good_response()
    degraded["pools"][0]["degraded"] = True
    degraded["pools"][0]["base_cents"] = 999
    degraded["pools"][0]["next_base_cents"] = 999
    engine = FakeEngine(degraded)
    await run_pricing_round(store, engine, MARKETPLACE_TENANT_ID, now=_NOW)
    stored = store.pricing_round(_round_id())
    assert stored is not None and stored.degraded is True
    assert stored.lottery_seed is None
    assert store.fills_for_round(MARKETPLACE_TENANT_ID, _round_id()) == []
    assert store.pricing_orders_for(MARKETPLACE_TENANT_ID)["ord-1"].status is PricingOrderStatus.OPEN
    again = await run_pricing_round(store, engine, MARKETPLACE_TENANT_ID, now=_NOW)
    assert again.noop is True
    assert store.fills_for_round(MARKETPLACE_TENANT_ID, _round_id()) == []

    later = _NOW + timedelta(seconds=900)
    cleared = _good_response()
    cleared["request_hash"] = "34" * 32
    engine.realtime = cleared
    await run_pricing_round(store, engine, MARKETPLACE_TENANT_ID, now=later)
    next_id = f"rt-{MARKETPLACE_TENANT_ID}-20260925T151500Z"
    fills = list(store.pricing_fills_for(MARKETPLACE_TENANT_ID).values())
    assert len(fills) == 1
    assert fills[0].round_id == next_id
    assert store.pricing_orders_for(MARKETPLACE_TENANT_ID)["ord-1"].status is PricingOrderStatus.FILLED
    await run_pricing_round(store, engine, MARKETPLACE_TENANT_ID, now=later)
    assert len(list(store.pricing_fills_for(MARKETPLACE_TENANT_ID).values())) == 1


@pytest.mark.asyncio
async def test_crash_retry_reuses_the_idempotency_key(monkeypatch) -> None:
    monkeypatch.setenv("PRICING_SERVICE_TOKEN", "server-secret")
    monkeypatch.setenv("HYPERMESH_PRICING_ROUND_INTERVAL_S", "900")
    store = _store()
    _seed(store)
    engine = FakeEngine(error=PricingEngineError("pricing engine timed out", attempts=3))
    await run_pricing_round(store, engine, MARKETPLACE_TENANT_ID, now=_NOW)
    assert store.pricing_round(_round_id()) is None
    engine.error = None
    engine.realtime = _good_response()
    await run_pricing_round(store, engine, MARKETPLACE_TENANT_ID, now=_NOW)
    realtime = [call for call in engine.calls if call["path"].endswith("/realtime")]
    assert len(realtime) == 2
    assert realtime[0]["key"] == realtime[1]["key"]
    seed = hmac.new(
        b"server-secret",
        f"hypermesh-lottery-v1|{_round_id()}".encode(),
        hashlib.sha256,
    ).digest()
    assert lottery_seed_for_round(_round_id()) == seed
    bare = hmac.new(b"server-secret", _round_id().encode(), hashlib.sha256).digest()
    assert bare != seed
    lottery = derive_lottery(seed, "ord-1")
    assert realtime[0]["body"]["orders"][0]["lottery"] == lottery
    assert realtime[1]["body"]["orders"][0]["lottery"] == lottery
    assert derive_lottery(bare, "ord-1") != lottery

    other = _store()
    _seed(other)
    monkeypatch.setenv("PRICING_SERVICE_TOKEN", "other-secret")
    other_engine = FakeEngine(_good_response())
    await run_pricing_round(other, other_engine, MARKETPLACE_TENANT_ID, now=_NOW)
    other_rt = [call for call in other_engine.calls if call["path"].endswith("/realtime")]
    assert other_rt[0]["key"] != realtime[0]["key"]


@pytest.mark.asyncio
async def test_engine_fill_is_capped_at_remaining_hours(monkeypatch, caplog) -> None:
    monkeypatch.setenv("HYPERMESH_PRICING_ROUND_INTERVAL_S", "900")
    store = _store()
    _seed(store)
    _prior_fill(store, "1")
    tenant = MARKETPLACE_TENANT_ID
    store.save_pricing_order(
        PricingOrder(
            order_id="ord-full",
            tenant_id=tenant,
            org_id="org-renter",
            pool_id=_POOL,
            rungs=[PricingRung(pool_id=_POOL, max_cents=200)],
            tip_cents=0,
            hours=Decimal("1"),
            pain=None,
            status=PricingOrderStatus.OPEN,
            prepay_ref=None,
            created_at=_PRIOR,
        )
    )
    store.save_pricing_fill(
        PricingFill(
            id=pricing_fill_id("rt-prior", "ord-full", _POOL, 0),
            tenant_id=tenant,
            round_id="rt-prior",
            order_id="ord-full",
            pool_id=_POOL,
            org_id="org-renter",
            rung_index=0,
            hours=Decimal("1"),
            device_id=None,
            lease_id=None,
            pay_cents=40,
            total_cents=40,
            tip_cents=0,
            lock_until=_PRIOR + timedelta(hours=1),
            ruleset_version="2026-09-25.2",
            engine_version="0.1.1",
        )
    )
    response = _good_response()
    response["fills"][0]["hours"] = "4"
    response["fills"].append(
        {
            "order_id": "ord-full",
            "org_id": "org-renter",
            "pool_id": _POOL,
            "rung_index": 0,
            "hours": "3",
            "pay_cents": 80,
            "tip_cents": 0,
            "tip_total_cents": 0,
            "total_cents": 240,
            "price_lock_hours": "3",
        }
    )
    with caplog.at_level(logging.WARNING, logger="hypermesh_service.pricing_round"):
        await run_pricing_round(store, FakeEngine(response), tenant, now=_NOW)
    this_round = store.fills_for_round(tenant, _round_id())
    assert [(row.order_id, row.hours) for row in this_round] == [("ord-1", Decimal("1"))]
    assert "capped from 4 hours to 1 remaining" in caplog.text
    assert "ord-full" in caplog.text
    assert "no hours remaining" in caplog.text
    saved = [
        row
        for row in store.pricing_fills_for(tenant).values()
        if row.order_id == "ord-1"
    ]
    assert sum((row.hours for row in saved), Decimal(0)) == Decimal("2")
    assert store.pricing_orders_for(tenant)["ord-1"].status is PricingOrderStatus.FILLED


def _validator_for(spec: dict, schema_name: str) -> Draft202012Validator:
    """Validate against one component of the vendored v0.1.1 OpenAPI document.

    Vendored from FyberLabs/hypermesh-pricing ``openapi/openapi.json`` at
    ``100abf0ec14818e8e1a80e8907b218fab5b5477e``. No release tag exists yet.
    """

    from referencing import Registry, Resource

    uri = "urn:hypermesh-pricing-v0.1.1"
    registry = Registry().with_resource(uri, Resource.opaque(spec))
    return Draft202012Validator(
        {"$ref": f"{uri}#/components/schemas/{schema_name}"},
        registry=registry,
    )


@pytest.mark.asyncio
async def test_round_bodies_match_the_vendored_v011_schema(monkeypatch) -> None:
    monkeypatch.setenv("HYPERMESH_PRICING_ROUND_INTERVAL_S", "900")
    spec = json.loads(
        (Path(__file__).parent / "fixtures" / "hypermesh-pricing-v0.1.1.openapi.json").read_text()
    )
    floors = _validator_for(spec, "FloorIn")
    rounds = _validator_for(spec, "RoundIn")
    store = _store()
    _seed(store)
    engine = FakeEngine(_good_response())
    await run_pricing_round(store, engine, MARKETPLACE_TENANT_ID, now=_NOW)
    floor_calls = [call for call in engine.calls if call["path"].endswith("/floors")]
    realtime_calls = [call for call in engine.calls if call["path"].endswith("/realtime")]
    assert len(floor_calls) == 1
    assert len(realtime_calls) == 1
    floors.validate(floor_calls[0]["body"])
    rounds.validate(realtime_calls[0]["body"])
    assert "tokens_per_sec" not in realtime_calls[0]["body"]
    assert "input_tokens_per_second" not in floor_calls[0]["body"]




@pytest.mark.asyncio
async def test_default_processing_policy_reaches_floor_and_round_requests(monkeypatch):
    monkeypatch.setenv("HYPERMESH_STABLECOIN_PROCESSING_BPS", "150")
    store = _store()
    _seed(store)
    costs = store.pricing_cost_inputs_for(MARKETPLACE_TENANT_ID)
    for key, cost in list(costs.items()):
        costs[key] = cost.model_copy(update={"processor_pct": None, "processor_fixed_cents": None})
    engine = FakeEngine(_good_response())
    await run_pricing_round(store, engine, MARKETPLACE_TENANT_ID, now=_NOW)
    floor = next(call["body"] for call in engine.calls if call["path"].endswith("/floors"))
    realtime = next(call["body"] for call in engine.calls if call["path"].endswith("/realtime"))
    assert Decimal(floor["processor_pct"]) == Decimal("0.015")
    assert Decimal(realtime["pools"][0]["processor_pct"]) == Decimal("0.015")
