"""Public rules card and persisted marketplace pool flags (WP-PAN-15)."""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.domain.models import (
    HardwareClass, PricingAlert, PricingAlertState, PricingPool,
    PricingPoolPrice, PricingRound, PricingRoundType,
)
from hypermesh_service.persist import _class_from_row
from hypermesh_service.pricing_client import PricingEngineError
from hypermesh_service.seed import MARKETPLACE_TENANT_ID
from hypermesh_service.store import HypermeshStore

PUBLIC_PRICING_PATH = "/api/v1/hypermesh/pricing/transparency"
router = APIRouter(prefix="/hypermesh", tags=["hypermesh"])


class PublicRuleset(BaseModel):
    # Only these public fields may cross the proxy; never forward raw upstream JSON.
    model_config = ConfigDict(strict=True, str_strip_whitespace=True)
    version: str = Field(min_length=1, max_length=64)
    active: Literal[True]
    public_summary: list[str] = Field(max_length=100)


class PublicPoolFlags(BaseModel):
    pool_id: str
    ruleset_version: str | None
    round_start: datetime | None
    at_floor: bool | None
    at_cap: bool | None
    boost_active: bool | None
    degraded: bool | None


class PricingTransparency(BaseModel):
    ruleset: PublicRuleset
    pools: list[PublicPoolFlags]


def public_pool_flags(store: HypermeshStore, *, now: datetime | None = None) -> list[PublicPoolFlags]:
    """Read persisted rows so another replica's completed rounds are visible.

    The request middleware binds RLS to the marketplace tenant. Every row is
    checked again here. Missing rounds yield unknown flags, never healthy ones.
    """
    now = now or datetime.now(UTC)
    tenant = MARKETPLACE_TENANT_ID

    def rows(table, model):
        return [
            (_class_from_row(payload) if model is HardwareClass else model.model_validate(payload))
            for payload in store._persist.load_rows(table, tenant, strict=True).values()
        ]

    public_classes = {
        row.id for row in rows("classes", HardwareClass)
        if row.tenant_id == tenant and row.public_sku
    }
    pools = {
        row.pool_id: row for row in rows("pricing_pools", PricingPool)
        if row.tenant_id == tenant and row.class_id in public_classes
    }
    rounds = {
        row.round_id: row for row in rows("pricing_rounds", PricingRound)
        if row.tenant_id == tenant and row.round_type == PricingRoundType.REALTIME
        and row.round_start <= now
    }
    latest = {}
    for price in rows("pricing_pool_prices", PricingPoolPrice):
        rnd = rounds.get(price.round_id)
        if (price.tenant_id != tenant or price.pool_id not in pools or rnd is None
                or price.ruleset_version != rnd.ruleset_version):
            continue
        previous = latest.get(price.pool_id)
        if previous is None or (rnd.round_start, rnd.round_id) > (
            previous[0].round_start, previous[0].round_id
        ):
            latest[price.pool_id] = (rnd, price)
    alert_pools = {
        row.pool_id for row in rows("pricing_alerts", PricingAlert)
        if row.tenant_id == tenant and row.state == PricingAlertState.OPEN
        and row.pool_id in pools
    }
    result = []
    for pool_id in sorted(pools):
        pair = latest.get(pool_id)
        rnd, price = pair if pair else (None, None)
        result.append(PublicPoolFlags(
            pool_id=pool_id,
            ruleset_version=price.ruleset_version if price else None,
            round_start=rnd.round_start if rnd else None,
            at_floor=price.at_floor if price else None,
            at_cap=price.at_cap if price else None,
            boost_active=price.boost_active if price else None,
            degraded=(True if pool_id in alert_pools else
                      bool(rnd.degraded or price.degraded) if pair else None),
        ))
    return result


@router.get(
    "/pricing/transparency",
    response_model=PricingTransparency,
    summary="Read public Hypermesh pricing rules and pool flags",
    description=(
        "No key required. Always reads public marketplace pools, regardless of "
        "tenant headers. Active rules are separate from each pool's recorded "
        "round version. Null flags mean no completed realtime round. "
        "This is transparency metadata, not a checkout quote."
    ),
    openapi_extra={"security": []},
    responses={503: {"description": "Pricing rules or pool state unavailable"}},
)
async def pricing_transparency(request: Request) -> PricingTransparency:
    try:
        raw = await request.app.state.pricing_client.active_ruleset()
        ruleset = PublicRuleset.model_validate(raw)
        pools = public_pool_flags(request.app.state.hm_store)
    except (PricingEngineError, ValidationError, SQLAlchemyError) as exc:
        # Do not expose upstream bodies, token names, or persistence payloads.
        raise HTTPException(status_code=503, detail="Pricing transparency unavailable") from exc
    return PricingTransparency(ruleset=ruleset, pools=pools)
