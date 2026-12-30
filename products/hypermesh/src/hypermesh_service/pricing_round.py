"""One realtime pricing round for each tenant that has pools.

The request is built from stored pools, the latest cost input, open orders,
and certified selling supply. Model throughput is not an input here. A later
per-token quote must read ``decode_tok_s`` off hypermesh scorecards. This
module does not read a tokens/s env var and does not invent one.

A cleared round is stored once. The same ``round_id`` or ``request_hash``
on a later run is a no-op. The lottery seed is HMAC-SHA256 with key ``PRICING_SERVICE_TOKEN`` and
message ``hypermesh-lottery-v1|<round_id>``, so a crash retry rebuilds the
same body and the same Idempotency-Key. The domain prefix keeps that seed
off any other use of the bearer. A dedicated lottery secret is a follow-up. The round is taken under a Postgres advisory
try-lock held on one dedicated connection (an in-process lock on the memory
session) and inserted with ``ON CONFLICT DO NOTHING``. A lost race does not
call the engine again and does not overwrite ``lottery_seed_commit``.
Engine failure and degraded output write one open
``hypermesh_pricing_alerts`` row per pool and leave the last positive price
in place. A degraded round is stored without fills and without revealing
the seed; orders stay open for the next bucket. A zero or null price is
never stored as a published quote. There is no local ``degraded_round``
fallback.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hypermesh_service.domain.models import (
    placement_blocked,
    Device,
    DuplicatePricingRoundError,
    HostType,
    LeaseKind,
    LeaseStatus,
    PathBState,
    PlaneRole,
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
    MARKETPLACE_SELL_STATES,
)
from hypermesh_service.fleet_health import DEFAULT_HEARTBEAT_STALE_S, heartbeat_is_stale
from hypermesh_service.pricing_client import (
    PricingEngineClient,
    PricingEngineError,
    canonical_request_hash,
)
from hypermesh_service.pricing_config import (
    pricing_round_interval_s,
    pricing_rounds_enabled,
    pricing_service_token,
)
from hypermesh_service.store import HypermeshStore

logger = logging.getLogger(__name__)

_COMMITTED_LEASE = frozenset(
    {LeaseStatus.PAID, LeaseStatus.STARTING, LeaseStatus.ACTIVE}
)
_OPEN_ORDER = frozenset({PricingOrderStatus.OPEN, PricingOrderStatus.PARTIAL})
_FILL_NS = uuid.UUID("6d0c9a1e-4b7f-5c2a-8e11-9a0b1c2d3e4f")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class LatestPoolPrice(BaseModel):
    """Published quote. ``degraded`` is false and both bases are positive."""

    model_config = ConfigDict(extra="forbid")

    pool_id: str
    round_id: str
    round_start: datetime
    base_cents: int = Field(gt=0)
    next_base_cents: int = Field(gt=0)
    reserve_cents: int = Field(ge=0)
    floor_cents: int | None = Field(default=None, ge=0)
    cap_cents: int = Field(ge=0)
    ruleset_version: str
    engine_version: str
    utilization: str
    boost_active: bool
    boost_multiple: str
    at_cap: bool
    at_floor: bool
    scarce: bool
    org_cap_applied: bool
    degraded: bool = False


class PricingRoundOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_id: uuid.UUID
    round_id: str | None = None
    noop: bool = False
    lock_denied: bool = False
    published_pools: list[str] = Field(default_factory=list)
    alerts: int = 0


def decimal_string(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def cents_to_dollars(cents: int) -> str:
    return decimal_string(Decimal(cents) / Decimal(100))


def take_fraction(kind: PricingPoolKind) -> str:
    from hypermesh_service.domain.money import configured_take_bps

    lease_kind = (
        LeaseKind.P1_HARDWARE if kind is PricingPoolKind.P1 else LeaseKind.P2_LOADED_MODEL
    )
    bps = configured_take_bps(lease_kind)
    return decimal_string(Decimal(bps) / Decimal(10_000))


def processor_fraction(value: Decimal | None) -> str | None:
    """Engine ``processor_pct`` is a fraction in ``[0, 1)``.

    Cost rows store Processor fees of 2.9 as percent points. A value at or above 1 is
    percent; a smaller value is already a fraction.
    """

    if value is None:
        return None
    if value >= 1:
        value = value / Decimal(100)
    return decimal_string(value)


def positive_cents(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value <= 0:
        return None
    return value


def lottery_commitment(round_seed: bytes) -> str:
    """sha256 of the secret seed bytes. Publish this before clearing."""

    if not round_seed:
        raise ValueError("round_seed must be non-empty bytes")
    return hashlib.sha256(round_seed).hexdigest()


def derive_lottery(round_seed: bytes, order_id: str) -> int:
    """HMAC-SHA256(seed, order_id), first 8 bytes, big-endian. Lower wins."""

    if not round_seed:
        raise ValueError("round_seed must be non-empty bytes")
    if not order_id:
        raise ValueError("order_id must be a non-empty string")
    digest = hmac.new(round_seed, order_id.encode("utf-8"), hashlib.sha256).digest()
    return int.from_bytes(digest[:8], "big")


_LOTTERY_DOMAIN = "hypermesh-lottery-v1|"


def lottery_seed_for_round(round_id: str) -> bytes:
    """32-byte seed for this round. Stable across a crash retry.

    HMAC-SHA256(key=``PRICING_SERVICE_TOKEN``, msg=``hypermesh-lottery-v1|``
    + ``round_id``). The domain prefix keeps this seed from matching any
    other HMAC of the same bearer. A dedicated Key Vault secret is a
    follow-up; this does not add one. The request body includes the derived
    lottery integers, so the same seed is the same ``request_hash`` and
    Idempotency-Key. An empty token still hashes; the timer does not start
    unless the token is set.
    """

    if not round_id:
        raise ValueError("round_id must be non-empty")
    secret = pricing_service_token().encode("utf-8")
    message = f"{_LOTTERY_DOMAIN}{round_id}".encode("utf-8")
    return hmac.new(secret, message, hashlib.sha256).digest()


def round_bucket(now: datetime, interval_s: float) -> datetime:
    width = int(interval_s)
    if width < 1:
        width = int(DEFAULT_INTERVAL_FALLBACK)
    moment = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    stamp = int(moment.timestamp())
    aligned = stamp - (stamp % width)
    return datetime.fromtimestamp(aligned, UTC)


DEFAULT_INTERVAL_FALLBACK = 900


def round_id_for(tenant_id: uuid.UUID, bucket: datetime) -> str:
    stamp = bucket.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"rt-{tenant_id}-{stamp}"


def pricing_fill_id(round_id: str, order_id: str, pool_id: str, rung_index: int) -> uuid.UUID:
    return uuid.uuid5(_FILL_NS, f"{round_id}|{order_id}|{pool_id}|{rung_index}")


def latest_pool_prices(store: HypermeshStore, tenant_id: uuid.UUID) -> list[LatestPoolPrice]:
    """Newest positive, non-degraded quote per pool. Zero and null stay out."""

    best: dict[str, LatestPoolPrice] = {}
    best_start: dict[str, datetime] = {}
    for price in store.pricing_pool_prices_for(tenant_id).values():
        if price.degraded:
            continue
        if positive_cents(price.base_cents) is None or positive_cents(price.next_base_cents) is None:
            continue
        rnd = store.pricing_round(price.round_id)
        if rnd is None or rnd.tenant_id != tenant_id or rnd.degraded:
            continue
        try:
            view = LatestPoolPrice(
                pool_id=price.pool_id,
                round_id=price.round_id,
                round_start=rnd.round_start,
                base_cents=price.base_cents,
                next_base_cents=price.next_base_cents,
                reserve_cents=price.reserve_cents,
                floor_cents=price.floor_cents,
                cap_cents=price.cap_cents,
                ruleset_version=price.ruleset_version,
                engine_version=rnd.engine_version,
                utilization=decimal_string(price.utilization),
                boost_active=price.boost_active,
                boost_multiple=decimal_string(price.boost_multiple),
                at_cap=price.at_cap,
                at_floor=price.at_floor,
                scarce=price.scarce,
                org_cap_applied=price.org_cap_applied,
                degraded=False,
            )
        except ValidationError:
            continue
        previous = best_start.get(price.pool_id)
        if previous is None or rnd.round_start >= previous:
            best[price.pool_id] = view
            best_start[price.pool_id] = rnd.round_start
    return [best[key] for key in sorted(best)]


async def pricing_round_tick(
    store: HypermeshStore,
    client: PricingEngineClient,
    *,
    now: datetime | None = None,
) -> list[PricingRoundOutcome]:
    """One scheduler tick. A disabled flag does not call the engine."""

    if not pricing_rounds_enabled():
        return []
    return await run_pricing_rounds(store, client, now=now)


async def run_pricing_round_loop(
    store: HypermeshStore,
    client: PricingEngineClient,
    stop: asyncio.Event,
    *, blocked=None,
) -> None:
    """Timer inside hypermesh-service, same shape as the fleet-health loop."""

    from hypermesh_service.enrollment_guard import wait_for_guard

    while not stop.is_set():
        if not await wait_for_guard(blocked, stop):
            return
        if pricing_rounds_enabled():
            try:
                await run_pricing_rounds(store, client)
            except Exception:
                from controlplane_api.metrics import record_pricing_round

                record_pricing_round(failed=True)
                logger.exception("pricing round failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=pricing_round_interval_s())
        except TimeoutError:
            continue


async def run_pricing_rounds(
    store: HypermeshStore,
    client: PricingEngineClient,
    *,
    now: datetime | None = None,
) -> list[PricingRoundOutcome]:
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    outcomes: list[PricingRoundOutcome] = []
    for tenant_id in sorted(store.pricing_pools, key=str):
        if not store.pricing_pools.get(tenant_id):
            continue
        outcomes.append(await run_pricing_round(store, client, tenant_id, now=moment))
    return outcomes


async def run_pricing_round(
    store: HypermeshStore,
    client: PricingEngineClient,
    tenant_id: uuid.UUID,
    *,
    now: datetime | None = None,
) -> PricingRoundOutcome:
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    bucket = round_bucket(moment, pricing_round_interval_s())
    round_id = round_id_for(tenant_id, bucket)
    already = _stored_round(store, tenant_id, round_id)
    if already is not None:
        return PricingRoundOutcome(tenant_id=tenant_id, round_id=already.round_id, noop=True)

    pools = sorted(store.pricing_pools_for(tenant_id).values(), key=lambda row: row.pool_id)
    if not pools:
        return PricingRoundOutcome(tenant_id=tenant_id, round_id=round_id, noop=True)

    if not store.try_pricing_round_lock(tenant_id, round_id):
        return PricingRoundOutcome(
            tenant_id=tenant_id, round_id=round_id, noop=True, lock_denied=True
        )
    try:
        return await _run_locked_round(
            store,
            client,
            tenant_id,
            pools,
            round_id=round_id,
            bucket=bucket,
            now=moment,
        )
    finally:
        store.release_pricing_round_lock(tenant_id, round_id)


def _stored_round(
    store: HypermeshStore, tenant_id: uuid.UUID, round_id: str
) -> PricingRound | None:
    """Memory first, then the shared session so another replica's insert is visible."""

    existing = store.pricing_round(round_id)
    if existing is not None and existing.tenant_id == tenant_id:
        return existing
    return store.persisted_pricing_round(tenant_id, round_id)


async def _run_locked_round(
    store: HypermeshStore,
    client: PricingEngineClient,
    tenant_id: uuid.UUID,
    pools: list[PricingPool],
    *,
    round_id: str,
    bucket: datetime,
    now: datetime,
) -> PricingRoundOutcome:
    """Caller holds the round lock. Re-read the session before calling the engine."""

    already = _stored_round(store, tenant_id, round_id)
    if already is not None:
        return PricingRoundOutcome(tenant_id=tenant_id, round_id=already.round_id, noop=True)

    seed = lottery_seed_for_round(round_id)
    deadline = client.deadline()
    built = await _build_request(
        store,
        client,
        tenant_id,
        pools,
        round_id=round_id,
        bucket=bucket,
        seed=seed,
        now=now,
        deadline=deadline,
    )
    if built is None:
        return PricingRoundOutcome(tenant_id=tenant_id, round_id=round_id, noop=True)
    body, floor_cents, host_counts = built
    preimage = canonical_request_hash(body)
    hashed = store.pricing_round_for_hash(tenant_id, preimage) or store.persisted_pricing_round_for_hash(
        tenant_id, preimage
    )
    if hashed is not None:
        return PricingRoundOutcome(tenant_id=tenant_id, round_id=hashed.round_id, noop=True)
    # The engine call is the gap where another replica could have won the insert.
    already = _stored_round(store, tenant_id, round_id)
    if already is not None:
        return PricingRoundOutcome(tenant_id=tenant_id, round_id=already.round_id, noop=True)

    try:
        response = await client.post_json(
            "/v1/rounds/realtime",
            body,
            idempotency_key=preimage,
            deadline=deadline,
        )
    except PricingEngineError as exc:
        from controlplane_api.metrics import record_pricing_round

        record_pricing_round(failed=True)
        logger.warning("pricing engine failed for %s: %s", round_id, exc)
        alerts = _alert_pools(
            store,
            tenant_id,
            [pool.pool_id for pool in pools],
            PricingAlertKind.ENGINE_UNREACHABLE,
            str(exc),
            now,
        )
        return PricingRoundOutcome(tenant_id=tenant_id, round_id=round_id, alerts=alerts)

    takes = {str(row["pool_id"]): str(row.get("take") or "") for row in body["pools"]}
    outcome = _persist_response(
        store,
        tenant_id,
        round_id=round_id,
        bucket=bucket,
        seed=seed,
        preimage=preimage,
        response=response,
        floor_cents=floor_cents,
        host_counts=host_counts,
        takes=takes,
        now=now,
    )
    from controlplane_api.metrics import record_pricing_round

    record_pricing_round(failed=False)
    return outcome


async def _build_request(
    store: HypermeshStore,
    client: PricingEngineClient,
    tenant_id: uuid.UUID,
    pools: list[PricingPool],
    *,
    round_id: str,
    bucket: datetime,
    seed: bytes,
    now: datetime,
    deadline: float,
) -> tuple[dict[str, Any], dict[str, int | None], dict[str, int]] | None:
    pool_bodies: list[dict[str, Any]] = []
    floor_cents: dict[str, int | None] = {}
    host_counts: dict[str, int] = {}
    for pool in pools:
        built = await _pool_body(
            store,
            client,
            tenant_id,
            pool,
            round_id=round_id,
            now=now,
            deadline=deadline,
        )
        if built is None:
            continue
        body, floor, hosts = built
        pool_bodies.append(body)
        floor_cents[pool.pool_id] = floor
        host_counts[pool.pool_id] = hosts
    if not pool_bodies:
        return None
    pinned = _pinned_ruleset(store, tenant_id, pool_bodies)
    pool_ids = {row["pool_id"] for row in pool_bodies}
    orders: list[dict[str, Any]] = []
    for order in sorted(
        store.pricing_orders_for(tenant_id).values(),
        key=lambda row: row.order_id,
    ):
        if order.pool_id not in pool_ids or order.status not in _OPEN_ORDER:
            continue
        remaining = _remaining_hours(
            order, _filled_hours(store, tenant_id, order.order_id)
        )
        if remaining <= 0:
            continue
        orders.append(_order_body(order, seed, hours=remaining))
    payload: dict[str, Any] = {
        "round_id": round_id,
        "round_start": bucket.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "pools": pool_bodies,
        "orders": orders,
    }
    # Name the last published ruleset so a newly active file does not reprice
    # this window. Omit it when there is no single published version; the
    # engine then uses the ruleset active at round_start.
    if pinned is not None:
        payload["ruleset_version"] = pinned
    return payload, floor_cents, host_counts


async def _pool_body(
    store: HypermeshStore,
    client: PricingEngineClient,
    tenant_id: uuid.UUID,
    pool: PricingPool,
    *,
    round_id: str,
    now: datetime,
    deadline: float,
) -> tuple[dict[str, Any], int | None, int] | None:
    last = _last_published_price(store, tenant_id, pool.pool_id)
    cost = _latest_cost(store, tenant_id, pool, now)
    take = take_fraction(pool.kind)
    floor_quote: dict[str, Any] | None = None
    if cost is not None:
        floor_quote = await _floor_quote(
            client,
            cost,
            pool,
            take=take,
            boost=_boost_applied(last),
            utilization=_trailing_util(store, tenant_id, pool.pool_id, now),
            round_id=round_id,
            deadline=deadline,
        )
    reserve = _reserve_cents(floor_quote, last)
    prev_base = positive_cents(last.next_base_cents) if last is not None else None
    if prev_base is None:
        prev_base = reserve
    if prev_base is None or reserve is None:
        return None
    supply, hosts = _supply(store, tenant_id, pool, now)
    body: dict[str, Any] = {
        "pool_id": pool.pool_id,
        "class_id": pool.class_id,
        "region": pool.region,
        "supply_hours": decimal_string(Decimal(supply)),
        "n_hosts": hosts,
        "reserve_cents": reserve,
        "prev_base_cents": prev_base,
        "trailing_util_24h": _trailing_util(store, tenant_id, pool.pool_id, now),
        "take": take,
    }
    if last is not None:
        body["boost"] = _boost_body(last.boost)
        body["ema_cents"] = last.next_ema_cents
    if floor_quote is not None and floor_quote.get("floor_usd"):
        body["floor_usd"] = str(floor_quote["floor_usd"])
    if cost is not None:
        _put_processor(body, cost)
    floor = positive_cents(floor_quote.get("floor_cents")) if floor_quote else None
    if floor is None and last is not None:
        floor = last.floor_cents
    return body, floor, hosts


async def _floor_quote(
    client: PricingEngineClient,
    cost: PricingCostInput,
    pool: PricingPool,
    *,
    take: str,
    boost: str,
    utilization: str,
    round_id: str,
    deadline: float,
) -> dict[str, Any] | None:
    body: dict[str, Any] = {
        "loaded_kw": decimal_string(cost.loaded_kw),
        "tariff_per_kwh": cents_to_dollars(cost.tariff_cents_per_kwh),
        "overhead": decimal_string(cost.overhead),
        "capex": cents_to_dollars(cost.capex_cents),
        "residual": decimal_string(cost.residual),
        "host_margin": decimal_string(cost.host_margin),
        "take": take,
        "boost": boost,
    }
    if utilization not in {"", "0"}:
        body["u"] = utilization
    _put_processor(body, cost)
    key = f"floor-{round_id}-{pool.pool_id}"
    try:
        return await client.post_json(
            "/v1/floors",
            body,
            idempotency_key=key[:200],
            deadline=deadline,
        )
    except PricingEngineError as exc:
        logger.warning("pricing floor failed for %s: %s", pool.pool_id, exc)
        return None


def _put_processor(body: dict[str, Any], cost: PricingCostInput) -> None:
    from hypermesh_service.processing_fees import configured_processing_fees

    # An explicit operator cost observation takes precedence. An unspecified
    # processor cost must not silently quote the stablecoin rail as fee-free.
    fraction = processor_fraction(cost.processor_pct)
    if fraction is None:
        fraction = decimal_string(configured_processing_fees().processor_fraction)
    body["processor_pct"] = fraction
    if cost.processor_fixed_cents is not None:
        body["processor_fixed_cents"] = cost.processor_fixed_cents
    if cost.expected_hours_per_txn is not None:
        body["expected_hours_per_txn"] = decimal_string(cost.expected_hours_per_txn)


def _pinned_ruleset(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    pool_bodies: list[dict[str, Any]],
) -> str | None:
    """The one ruleset already published for these pools, if they agree."""

    versions: set[str] = set()
    for row in pool_bodies:
        last = _last_published_price(store, tenant_id, str(row["pool_id"]))
        if last is None or not last.ruleset_version:
            continue
        versions.add(last.ruleset_version)
    if len(versions) != 1:
        return None
    return next(iter(versions))


def _reserve_cents(
    floor_quote: dict[str, Any] | None,
    last: PricingPoolPrice | None,
) -> int | None:
    if floor_quote is not None:
        quoted = positive_cents(floor_quote.get("reserve_cents"))
        if quoted is not None:
            return quoted
    if last is not None:
        return positive_cents(last.reserve_cents)
    return None


def _boost_applied(last: PricingPoolPrice | None) -> str:
    if last is None:
        return "1"
    return last.boost.applied or "1"


def _boost_body(boost: PricingBoost) -> dict[str, Any]:
    body: dict[str, Any] = {"applied": boost.applied, "direction": int(boost.direction)}
    if boost.prev_trail is not None:
        body["prev_trail"] = boost.prev_trail
    return body


def _filled_hours(store: HypermeshStore, tenant_id: uuid.UUID, order_id: str) -> Decimal:
    """Hours already stored for this order. Unsaved engine rows do not count."""

    total = Decimal(0)
    for fill in store.pricing_fills_for(tenant_id).values():
        if fill.order_id == order_id:
            total += fill.hours
    return total


def _remaining_hours(order: PricingOrder, filled: Decimal) -> Decimal:
    remaining = order.hours - filled
    if remaining < 0:
        return Decimal(0)
    return remaining


def _order_body(order: PricingOrder, seed: bytes, *, hours: Decimal) -> dict[str, Any]:
    body: dict[str, Any] = {
        "order_id": order.order_id,
        "org_id": order.org_id,
        "lottery": derive_lottery(seed, order.order_id),
        "tip_cents": order.tip_cents,
        "hours": decimal_string(hours),
        "rungs": [_rung_body(rung) for rung in order.rungs],
    }
    if order.pain is not None:
        body["pain"] = {
            "fallen_back": dict(order.pain.fallen_back),
            "confirmed": order.pain.confirmed,
            "notify_count": order.pain.notify_count,
        }
    return body


def _rung_body(rung: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"pool_id": rung.pool_id, "max_cents": rung.max_cents}
    for name in (
        "willingness_cents",
        "notify_cents",
        "confirm_cents",
        "auto_fallback_cents",
        "stop_cents",
    ):
        value = getattr(rung, name)
        if value is not None:
            body[name] = value
    return body


def _persist_response(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    *,
    round_id: str,
    bucket: datetime,
    seed: bytes,
    preimage: str,
    response: dict[str, Any],
    floor_cents: dict[str, int | None],
    host_counts: dict[str, int],
    takes: dict[str, str],
    now: datetime,
) -> PricingRoundOutcome:
    ruleset = str(response.get("ruleset_version") or "").strip()
    engine = str(response.get("engine_version") or "").strip()
    request_hash = str(response.get("request_hash") or "").strip().lower()
    pools_out = response.get("pools")
    if (
        not ruleset
        or not engine
        or _SHA256.fullmatch(request_hash) is None
        or not isinstance(pools_out, list)
    ):
        alerts = _alert_pools(
            store,
            tenant_id,
            list(floor_cents),
            PricingAlertKind.ENGINE_UNREACHABLE,
            "pricing engine response missing version, request_hash, or pools",
            now,
        )
        return PricingRoundOutcome(tenant_id=tenant_id, round_id=round_id, alerts=alerts)

    known = store.pricing_round(round_id) or store.pricing_round_for_hash(tenant_id, request_hash)
    if known is None and request_hash != preimage:
        known = store.pricing_round_for_hash(tenant_id, preimage)
    if known is not None:
        return PricingRoundOutcome(tenant_id=tenant_id, round_id=known.round_id, noop=True)

    published: list[PricingPoolPrice] = []
    withheld: list[str] = []
    degraded_any = False
    for raw in pools_out:
        if not isinstance(raw, dict):
            continue
        pool_id = str(raw.get("pool_id") or "")
        degraded = bool(raw.get("degraded"))
        degraded_any = degraded_any or degraded
        base = positive_cents(raw.get("base_cents"))
        nxt = positive_cents(raw.get("next_base_cents"))
        if degraded or base is None or nxt is None or not pool_id:
            if pool_id:
                withheld.append(pool_id)
            continue
        try:
            published.append(
                _price_row(
                    raw,
                    tenant_id=tenant_id,
                    round_id=round_id,
                    floor_cents=floor_cents.get(pool_id),
                    n_hosts=host_counts.get(pool_id, 0),
                    take=takes.get(pool_id, ""),
                )
            )
        except (ValidationError, ValueError, KeyError, ArithmeticError):
            withheld.append(pool_id)

    if not published:
        kind = (
            PricingAlertKind.DEGRADED_ROUNDS
            if degraded_any or withheld
            else PricingAlertKind.ENGINE_UNREACHABLE
        )
        alerts = _alert_pools(
            store,
            tenant_id,
            withheld or list(floor_cents),
            kind,
            "degraded or non-positive price withheld; last good price kept",
            now,
        )
        if degraded_any:
            _insert_round_only(
                store,
                tenant_id,
                round_id=round_id,
                bucket=bucket,
                seed=seed,
                preimage=preimage,
                request_hash=request_hash,
                ruleset=ruleset,
                engine=engine,
                degraded=True,
                now=now,
            )
        return PricingRoundOutcome(tenant_id=tenant_id, round_id=round_id, alerts=alerts)

    inserted = _insert_round_only(
        store,
        tenant_id,
        round_id=round_id,
        bucket=bucket,
        seed=seed,
        preimage=preimage,
        request_hash=request_hash,
        ruleset=ruleset,
        engine=engine,
        degraded=False,
        now=now,
    )
    if not inserted:
        return PricingRoundOutcome(tenant_id=tenant_id, round_id=round_id, noop=True)

    for price in published:
        store.save_pool_price(price)
    _save_fills(
        store,
        tenant_id,
        round_id=round_id,
        bucket=bucket,
        response=response,
        ruleset=ruleset,
        engine=engine,
        published_ids={price.pool_id for price in published},
    )
    _update_orders(store, tenant_id, response)
    store.reveal_pricing_lottery_seed(tenant_id, round_id, seed.hex())
    for price in published:
        _resolve_alerts(store, tenant_id, price.pool_id, now)
    alerts = 0
    if withheld:
        alerts = _alert_pools(
            store,
            tenant_id,
            withheld,
            PricingAlertKind.DEGRADED_ROUNDS,
            "pool price withheld; last good price kept",
            now,
        )
    return PricingRoundOutcome(
        tenant_id=tenant_id,
        round_id=round_id,
        published_pools=[price.pool_id for price in published],
        alerts=alerts,
    )


def _price_row(
    raw: dict[str, Any],
    *,
    tenant_id: uuid.UUID,
    round_id: str,
    floor_cents: int | None,
    n_hosts: int,
    take: str,
) -> PricingPoolPrice:
    boost_raw = raw.get("boost") if isinstance(raw.get("boost"), dict) else {}
    boost = PricingBoost(
        applied=str(boost_raw.get("applied") or "1"),
        direction=int(boost_raw.get("direction") or 0),
        prev_trail=(
            str(boost_raw["prev_trail"]) if boost_raw.get("prev_trail") is not None else None
        ),
    )
    return PricingPoolPrice(
        round_id=round_id,
        pool_id=str(raw["pool_id"]),
        tenant_id=tenant_id,
        base_cents=int(raw["base_cents"]),
        next_base_cents=int(raw["next_base_cents"]),
        floor_cents=floor_cents,
        reserve_cents=int(raw["reserve_cents"]),
        cap_cents=int(raw["cap_cents"]),
        utilization=Decimal(str(raw["utilization"])),
        demand_hours=Decimal(str(raw["demand_hours"])),
        supply_hours=Decimal(str(raw["supply_hours"])),
        supply_clamped=bool(raw.get("supply_clamped")),
        reserve_source=str(raw.get("reserve_source") or "engine"),
        rationed=bool(raw.get("rationed")),
        boost_active=bool(raw.get("boost_active")),
        boost_multiple=Decimal(str(raw.get("boost_multiple") or "1")),
        at_cap=bool(raw.get("at_cap")),
        at_floor=bool(raw.get("at_floor")),
        scarce=bool(raw.get("scarce")),
        org_cap_applied=bool(raw.get("org_cap_applied")),
        degraded=False,
        ruleset_version=str(raw.get("ruleset_version") or ""),
        boost=boost,
        next_ema_cents=int(raw["next_ema_cents"]),
        trailing_state={
            "trailing_util_24h": str(raw["utilization"]),
            "n_hosts": n_hosts,
            "take": take,
        },
    )


def _insert_round_only(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    *,
    round_id: str,
    bucket: datetime,
    seed: bytes,
    preimage: str,
    request_hash: str,
    ruleset: str,
    engine: str,
    degraded: bool,
    now: datetime,
) -> bool:
    row = PricingRound(
        round_id=round_id,
        tenant_id=tenant_id,
        round_start=bucket,
        round_type=PricingRoundType.REALTIME,
        ruleset_version=ruleset,
        engine_version=engine,
        degraded=degraded,
        request_hash=request_hash,
        idempotency_key=preimage,
        lottery_seed_commit=lottery_commitment(seed),
        lottery_seed=None,
        created_at=now,
    )
    try:
        store.insert_pricing_round(row)
    except DuplicatePricingRoundError:
        return False
    return True


def _save_fills(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    *,
    round_id: str,
    bucket: datetime,
    response: dict[str, Any],
    ruleset: str,
    engine: str,
    published_ids: set[str] | None,
) -> None:
    fills = response.get("fills")
    if not isinstance(fills, list):
        return
    lock_max = response.get("price_lock_hours_max")
    for raw in fills:
        if not isinstance(raw, dict):
            continue
        pool_id = str(raw.get("pool_id") or "")
        order_id = str(raw.get("order_id") or "")
        if published_ids is not None and pool_id not in published_ids:
            continue
        order = store.pricing_orders_for(tenant_id).get(order_id)
        if order is None:
            continue
        pay = positive_cents(raw.get("pay_cents"))
        if pay is None:
            continue
        try:
            hours = Decimal(str(raw["hours"]))
            if hours <= 0:
                continue
            remaining = _remaining_hours(
                order, _filled_hours(store, tenant_id, order_id)
            )
            if remaining <= 0:
                logger.warning(
                    "pricing fill skipped for %s order %s; no hours remaining",
                    round_id,
                    order_id,
                )
                continue
            if hours > remaining:
                logger.warning(
                    "pricing fill for %s order %s capped from %s hours to %s remaining",
                    round_id,
                    order_id,
                    hours,
                    remaining,
                )
                hours = remaining
            lock_hours = raw.get("price_lock_hours")
            if lock_hours is None:
                lock_hours = lock_max if lock_max is not None else hours
            span = Decimal(str(lock_hours))
            if span <= 0:
                span = hours
            fill = PricingFill(
                id=pricing_fill_id(round_id, order_id, pool_id, int(raw["rung_index"])),
                tenant_id=tenant_id,
                round_id=round_id,
                order_id=order_id,
                pool_id=pool_id,
                org_id=str(raw["org_id"]),
                rung_index=int(raw["rung_index"]),
                hours=hours,
                device_id=None,
                lease_id=None,
                pay_cents=pay,
                total_cents=int(raw["total_cents"]),
                tip_cents=int(raw.get("tip_cents") or 0),
                lock_until=bucket + timedelta(hours=float(span)),
                ruleset_version=str(raw.get("ruleset_version") or ruleset),
                engine_version=engine,
            )
        except (ValidationError, ValueError, KeyError, ArithmeticError):
            continue
        store.save_pricing_fill(fill)


def _update_orders(store: HypermeshStore, tenant_id: uuid.UUID, response: dict[str, Any]) -> None:
    """Status follows hours that were saved, including earlier rounds.

    A fill the engine returned for a withheld pool has no row, so it cannot
    mark the order filled.
    """

    unfilled = {
        str(raw.get("order_id"))
        for raw in (response.get("unfilled") or [])
        if isinstance(raw, dict)
    }
    pain_by_order = response.get("pain_by_order")
    if not isinstance(pain_by_order, dict):
        pain_by_order = {}
    for order in list(store.pricing_orders_for(tenant_id).values()):
        if order.status not in _OPEN_ORDER:
            continue
        filled = _filled_hours(store, tenant_id, order.order_id)
        if filled <= 0 and order.order_id in unfilled:
            status = PricingOrderStatus.UNFILLED
        elif filled >= order.hours and filled > 0:
            status = PricingOrderStatus.FILLED
        elif filled > 0:
            status = PricingOrderStatus.PARTIAL
        else:
            status = order.status
        pain = order.pain
        raw_pain = pain_by_order.get(order.order_id)
        if isinstance(raw_pain, dict):
            try:
                pain = PricingPain.model_validate(raw_pain)
            except ValidationError:
                pain = order.pain
        if status is order.status and pain == order.pain:
            continue
        store.save_pricing_order(order.model_copy(update={"status": status, "pain": pain}))


def _last_published_price(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    pool_id: str,
) -> PricingPoolPrice | None:
    views = {row.pool_id: row for row in latest_pool_prices(store, tenant_id)}
    view = views.get(pool_id)
    if view is None:
        return None
    return store.pool_price(tenant_id, view.round_id, pool_id)


def _latest_cost(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    pool: PricingPool,
    now: datetime,
) -> PricingCostInput | None:
    class_rows = [
        row
        for row in store.pricing_cost_inputs_for(tenant_id).values()
        if row.class_id == pool.class_id and row.effective_from <= now
    ]
    if class_rows:
        return max(class_rows, key=lambda row: row.effective_from)
    device_ids = {
        device.id
        for device in store.devices_for(tenant_id).values()
        if device.class_id == pool.class_id
    }
    device_rows = [
        row
        for row in store.pricing_cost_inputs_for(tenant_id).values()
        if row.device_id in device_ids and row.effective_from <= now
    ]
    if not device_rows:
        return None
    return max(device_rows, key=lambda row: row.effective_from)


def _trailing_util(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    pool_id: str,
    now: datetime,
) -> str:
    window_start = now - timedelta(hours=24)
    samples: list[Decimal] = []
    for price in store.pricing_pool_prices_for(tenant_id).values():
        if price.pool_id != pool_id or price.degraded:
            continue
        if positive_cents(price.base_cents) is None:
            continue
        rnd = store.pricing_round(price.round_id)
        if rnd is None or rnd.degraded or rnd.round_start < window_start:
            continue
        samples.append(price.utilization)
    if not samples:
        return "0"
    mean = sum(samples, Decimal(0)) / Decimal(len(samples))
    return decimal_string(mean)


def _supply(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    pool: PricingPool,
    now: datetime,
) -> tuple[int, int]:
    """Free box-hours in the next 1 hour block, and the selling host count."""

    config = store.fleet_health_config_for(tenant_id).get(tenant_id)
    stale_s = config.heartbeat_stale_s if config is not None else DEFAULT_HEARTBEAT_STALE_S
    selling = [
        device
        for device in store.devices_for(tenant_id).values()
        if _selling_box(device, pool.class_id, now, stale_s)
    ]
    committed = _committed_device_ids(store, tenant_id, now)
    free = sum(1 for device in selling if device.id not in committed)
    return free, len(selling)


def _selling_box(device: Device, class_id: str, now: datetime, stale_s: int) -> bool:
    if device.class_id != class_id:
        return False
    if device.role is not PlaneRole.HOST or device.host_type is not HostType.MODEL:
        return False
    if device.private_host:
        return False
    if not device.enrolled or device.lab or placement_blocked(device) or device.reboot_required or device.selling_held:
        return False
    if device.sell_state not in MARKETPLACE_SELL_STATES:
        return False
    from hypermesh_service.recertification import certification_current
    if device.path_b_state is not PathBState.GREEN or not certification_current(device, now=now):
        return False
    if device.last_heartbeat_at is None:
        return False
    if heartbeat_is_stale(device.last_heartbeat_at, stale_s, now):
        return False
    return True


def _committed_device_ids(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    now: datetime,
) -> set[uuid.UUID]:
    committed: set[uuid.UUID] = set()
    for lease in store.leases_for(tenant_id).values():
        if lease.device_id is not None and lease.status in _COMMITTED_LEASE:
            committed.add(lease.device_id)
    for fill in store.pricing_fills_for(tenant_id).values():
        if fill.device_id is not None and fill.lock_until > now:
            committed.add(fill.device_id)
    return committed


def _alert_pools(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    pool_ids: list[str],
    kind: PricingAlertKind,
    detail: str,
    now: datetime,
) -> int:
    count = 0
    seen: set[str] = set()
    for pool_id in pool_ids:
        if not pool_id or pool_id in seen:
            continue
        seen.add(pool_id)
        if store.pricing_pools_for(tenant_id).get(pool_id) is None:
            continue
        _open_alert(store, tenant_id, pool_id, kind, detail, now)
        count += 1
    return count


def _open_alert(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    pool_id: str,
    kind: PricingAlertKind,
    detail: str,
    now: datetime,
) -> PricingAlert:
    text = detail[:256]
    for alert in store.pricing_alerts_for(tenant_id).values():
        if (
            alert.pool_id == pool_id
            and alert.device_id is None
            and alert.kind is kind
            and alert.state is PricingAlertState.OPEN
        ):
            updated = alert.model_copy(update={"last_seen": now, "detail": text})
            store.save_pricing_alert(updated)
            return updated
    row = PricingAlert(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        pool_id=pool_id,
        device_id=None,
        kind=kind,
        state=PricingAlertState.OPEN,
        first_seen=now,
        last_seen=now,
        resolved_at=None,
        detail=text,
    )
    store.save_pricing_alert(row)
    return row


def _resolve_alerts(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    pool_id: str,
    now: datetime,
) -> None:
    for alert in list(store.pricing_alerts_for(tenant_id).values()):
        if alert.pool_id != pool_id or alert.device_id is not None:
            continue
        if alert.state is not PricingAlertState.OPEN:
            continue
        store.save_pricing_alert(
            alert.model_copy(
                update={
                    "state": PricingAlertState.RESOLVED,
                    "resolved_at": now,
                    "last_seen": now,
                }
            )
        )

