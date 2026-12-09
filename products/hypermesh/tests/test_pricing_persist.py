"""Pricing schema persistence. Memory roundtrip, round_id uniqueness, one Alembic head."""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from hypermesh_service.domain.models import (
    DuplicatePricingRoundError,
    Lease,
    LeaseKind,
    LeaseStatus,
    PricingAlert,
    PricingAlertKind,
    PricingAlertState,
    PricingBoost,
    PricingCostInput,
    PricingFill,
    PricingOrder,
    PricingOrderStatus,
    PricingPain,
    PricingPool,
    PricingPoolKind,
    PricingPoolPrice,
    PricingRound,
    PricingRoundType,
    PricingRung,
    PricingSupplyTier,
    pricing_pool_id,
)
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.seed import (MARKETPLACE_TENANT_ID)
from hypermesh_service.store import HypermeshStore

_REPO = Path(__file__).resolve().parents[3]
_PRICING = "0044_pricing_schema"
_PARENT = "0043_device_host_type"
_LEASE = "0045_lease_failed_at"
_EVENTS = "0046_controlplane_events"
_IDEMPOTENCY = "0047_event_handler_idempotency"
_HEAD = "0053_onboarding_runs"
_HASH = "ab" * 32
_COMMIT = "cd" * 32
_SEED = "ef" * 16


def _now() -> datetime:
    return datetime(2026, 9, 25, 15, 0, tzinfo=UTC)


def _pool() -> PricingPool:
    return PricingPool(
        pool_id=pricing_pool_id("agx-large"),
        tenant_id=MARKETPLACE_TENANT_ID,
        class_id="agx-large",
        region="default",
        kind=PricingPoolKind.P1,
        created_at=_now(),
    )


def _round(*, round_id: str = "rt-20260925T1500Z", idempotency_key: str = "idem-1") -> PricingRound:
    return PricingRound(
        round_id=round_id,
        tenant_id=MARKETPLACE_TENANT_ID,
        round_start=_now(),
        round_type=PricingRoundType.REALTIME,
        ruleset_version="2026-09-25.1",
        engine_version="0.1.1",
        degraded=False,
        request_hash=_HASH,
        idempotency_key=idempotency_key,
        lottery_seed_commit=_COMMIT,
        lottery_seed=None,
        created_at=_now(),
    )


def _price() -> PricingPoolPrice:
    return PricingPoolPrice(
        round_id="rt-20260925T1500Z",
        pool_id=pricing_pool_id("agx-large"),
        tenant_id=MARKETPLACE_TENANT_ID,
        base_cents=42,
        next_base_cents=43,
        floor_cents=30,
        reserve_cents=36,
        cap_cents=108,
        utilization=Decimal("0.70"),
        demand_hours=Decimal("2"),
        supply_hours=Decimal("4"),
        supply_clamped=False,
        reserve_source="floor",
        rationed=False,
        boost_active=True,
        boost_multiple=Decimal("1.3"),
        at_cap=False,
        at_floor=False,
        scarce=True,
        org_cap_applied=False,
        degraded=False,
        ruleset_version="2026-09-25.1",
        boost=PricingBoost(applied="1.3", direction=1, prev_trail="0.40"),
        next_ema_cents=41,
        trailing_state={"trailing_util_24h": "0.40", "n_hosts": 4, "take": "0.08"},
        supply_tiers=[PricingSupplyTier(reserve_cents=36, hours=Decimal("3"))],
    )


def _order() -> PricingOrder:
    pool_id = pricing_pool_id("agx-large")
    return PricingOrder(
        order_id="ord-1",
        tenant_id=MARKETPLACE_TENANT_ID,
        org_id="org-renter",
        pool_id=pool_id,
        rungs=[PricingRung(pool_id=pool_id, max_cents=80, stop_cents=20)],
        tip_cents=4,
        hours=Decimal("2"),
        pain=PricingPain(confirmed=False, notify_count=1, fallen_back={"0": False}),
        status=PricingOrderStatus.OPEN,
        prepay_ref=None,
        created_at=_now(),
    )


def _fill() -> PricingFill:
    return PricingFill(
        id=uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"),
        tenant_id=MARKETPLACE_TENANT_ID,
        round_id="rt-20260925T1500Z",
        order_id="ord-1",
        pool_id=pricing_pool_id("agx-large"),
        org_id="org-renter",
        rung_index=0,
        hours=Decimal("2"),
        device_id=None,
        lease_id=None,
        pay_cents=46,
        total_cents=92,
        tip_cents=4,
        lock_until=_now() + timedelta(hours=4),
        ruleset_version="2026-09-25.1",
        engine_version="0.1.1",
    )


def _cost() -> PricingCostInput:
    return PricingCostInput(
        id=uuid.UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc"),
        tenant_id=MARKETPLACE_TENANT_ID,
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
        source="ruleset",
        effective_from=_now(),
    )


def _alert() -> PricingAlert:
    return PricingAlert(
        id=uuid.UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd"),
        tenant_id=MARKETPLACE_TENANT_ID,
        pool_id=pricing_pool_id("agx-large"),
        device_id=None,
        kind=PricingAlertKind.DEGRADED_ROUNDS,
        state=PricingAlertState.OPEN,
        first_seen=_now(),
        last_seen=_now(),
        resolved_at=None,
        detail="2 degraded rounds",
    )


def test_pricing_rows_roundtrip_through_a_new_store() -> None:
    session = MemoryPersistSession()
    store = HypermeshStore(session)
    store.save_pricing_pool(_pool())
    store.insert_pricing_round(_round())
    store.save_pool_price(_price())
    store.save_pricing_order(_order())
    store.save_pricing_fill(_fill())
    store.save_pricing_cost_input(_cost())
    store.save_pricing_alert(_alert())
    revealed = store.reveal_pricing_lottery_seed(
        MARKETPLACE_TENANT_ID, "rt-20260925T1500Z", _SEED
    )
    assert revealed.lottery_seed == _SEED

    lease = Lease(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        kind=LeaseKind.P1_HARDWARE,
        status=LeaseStatus.OFFERED,
        renter_user_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        class_id="agx-large",
        reserved_hours=1,
        created_at=_now(),
        ruleset_version="2026-09-25.1",
    )
    assert "ruleset_version" not in lease.model_dump()
    store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = lease

    revived = HypermeshStore(session)
    assert revived.pricing_pools_for(MARKETPLACE_TENANT_ID)["agx-large@default"].model_dump(
        mode="json"
    ) == _pool().model_dump(mode="json")
    stored_round = revived.pricing_rounds_for(MARKETPLACE_TENANT_ID)["rt-20260925T1500Z"]
    assert stored_round.lottery_seed == _SEED
    assert stored_round.ruleset_version == "2026-09-25.1"
    assert stored_round.engine_version == "0.1.1"
    assert stored_round.request_hash == _HASH
    assert revived.pool_price(MARKETPLACE_TENANT_ID, "rt-20260925T1500Z", "agx-large@default").model_dump(
        mode="json"
    ) == _price().model_dump(mode="json")
    order = revived.pricing_orders_for(MARKETPLACE_TENANT_ID)["ord-1"]
    assert order.prepay_ref is None
    assert order.rungs[0].max_cents == 80
    assert order.pain is not None and order.pain.notify_count == 1
    fill = revived.fills_for_round(MARKETPLACE_TENANT_ID, "rt-20260925T1500Z")[0]
    assert fill.device_id is None
    assert fill.lease_id is None
    assert fill.pay_cents == 46
    assert fill.total_cents == 92
    assert fill.model_dump(mode="json") == _fill().model_dump(mode="json")
    cost = revived.pricing_cost_inputs_for(MARKETPLACE_TENANT_ID)[_cost().id]
    assert cost.device_id is None
    assert cost.class_id == "agx-large"
    assert cost.processor_fixed_cents == 30
    assert cost.model_dump(mode="json") == _cost().model_dump(mode="json")
    alert = revived.pricing_alerts_for(MARKETPLACE_TENANT_ID)[_alert().id]
    assert alert.device_id is None
    assert alert.pool_id == "agx-large@default"
    restored_lease = revived.leases_for(MARKETPLACE_TENANT_ID)[lease.id]
    assert restored_lease.ruleset_version == "2026-09-25.1"


def test_round_id_is_unique() -> None:
    store = HypermeshStore(MemoryPersistSession())
    store.insert_pricing_round(_round())
    with pytest.raises(DuplicatePricingRoundError) as dup:
        store.insert_pricing_round(_round(idempotency_key="idem-2"))
    assert dup.value.round_id == "rt-20260925T1500Z"
    with pytest.raises(DuplicatePricingRoundError):
        store.insert_pricing_round(_round(round_id="rt-other", idempotency_key="idem-1"))
    assert len(store.pricing_rounds_for(MARKETPLACE_TENANT_ID)) == 1


def test_ruleset_and_engine_version_are_required() -> None:
    body = _round().model_dump()
    body.pop("ruleset_version")
    with pytest.raises(ValidationError):
        PricingRound.model_validate(body)
    fill = _fill().model_dump()
    fill["engine_version"] = ""
    with pytest.raises(ValidationError):
        PricingFill.model_validate(fill)


def test_cost_input_is_one_of_device_or_class() -> None:
    body = _cost().model_dump()
    body["device_id"] = str(uuid.uuid4())
    with pytest.raises(ValidationError):
        PricingCostInput.model_validate(body)
    body["device_id"] = None
    body["class_id"] = None
    with pytest.raises(ValidationError):
        PricingCostInput.model_validate(body)
