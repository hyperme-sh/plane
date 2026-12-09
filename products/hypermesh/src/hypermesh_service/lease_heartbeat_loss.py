"""Fail a live lease when its host stops heartbeating.

A stale heartbeat on its own only blocks new offers and new lease starts.
A host that stays silent for the fleet stale window plus
``HYPERMESH_LEASE_OFFLINE_GRACE_S`` (default 120 seconds) is treated as
offline. Each ``starting`` or ``active`` lease on it is failed with reason
``host_offline`` through :func:`fail_lease`, which posts the billing row to
payment provider ``/undelivered`` so the standard host-failure refund rule
applies.

The failure time is the host's last heartbeat. For an active lease it is
never earlier than activation. Time after the last heartbeat is not counted
as delivered.

A heartbeat that arrives before the grace period runs out keeps the lease.
Plane downtime does not count against a host: the clock starts no earlier
than this process's start, so hosts get the full window to reconnect after
a restart.

Replicas race on a conditional update that stamps ``failed_at`` only while
the lease is still in the same status and has no recorded failure. Only the
replica that wins the update fails the lease, so a lease is failed and
settled once. Window completion, a clean lease stop, and a renter close use
the same conditional update, so they cannot end a lease this sweep has
claimed. If the winner stops before the lease reaches ``failed``, a later
sweep finishes it ``HYPERMESH_LEASE_OFFLINE_RETRY_S`` (default 120 seconds)
after the claim was due, even if the host has come back. The same applies to
a failure recorded by another path that never finished. payment provider
returns the first settlement for a repeat call on the same billing row.

Each pass walks persisted tenants, takes a per-tenant advisory lock so one
replica sweeps a tenant at a time, and reads only ``starting`` and
``active`` lease rows for offline failure. The same timer also recovers
committed self-use starts and expires abandoned self-use reservations.
"""

from __future__ import annotations

from fastapi import HTTPException

import asyncio
import logging
import math
import os
import uuid
from datetime import UTC, datetime, timedelta

from hypermesh_service.domain.models import Device, Lease, LeaseStatus
from hypermesh_service.fleet_health import (
    DEFAULT_HEARTBEAT_STALE_S,
    ensure_fleet_health_config,
)
from hypermesh_service.heartbeat_grace import process_started_at
from hypermesh_service.leases import fail_lease, retry_self_use_start
from hypermesh_service.payment_client import PaymentClient
from hypermesh_service.store import HypermeshStore

logger = logging.getLogger(__name__)

REASON_HOST_OFFLINE = "host_offline"
REASON_RECORDED_FAILURE = "recorded host failure"

DEFAULT_OFFLINE_GRACE_S = 120.0
DEFAULT_OFFLINE_RETRY_S = 120.0
DEFAULT_OFFLINE_SWEEP_INTERVAL_S = 30.0

_WATCHED = frozenset({LeaseStatus.STARTING, LeaseStatus.ACTIVE})


def _env_seconds(name: str, default: float, *, minimum: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("%s=%r is not a number; using %s", name, raw, default)
        return default
    if not math.isfinite(value) or value < minimum:
        logger.warning("%s=%r is below %s; using %s", name, raw, minimum, default)
        return default
    return value


def offline_grace_s() -> float:
    """Seconds past the stale window before a live lease fails.

    ``HYPERMESH_LEASE_OFFLINE_GRACE_S``. Zero fails as soon as the
    heartbeat is stale.
    """

    return _env_seconds("HYPERMESH_LEASE_OFFLINE_GRACE_S", DEFAULT_OFFLINE_GRACE_S, minimum=0.0)


def offline_retry_s() -> float:
    """Age of an unfinished claim before another sweep completes it.

    ``HYPERMESH_LEASE_OFFLINE_RETRY_S``.
    """

    return _env_seconds("HYPERMESH_LEASE_OFFLINE_RETRY_S", DEFAULT_OFFLINE_RETRY_S, minimum=1.0)


def offline_sweep_interval_s() -> float:
    """``HYPERMESH_LEASE_OFFLINE_SWEEP_INTERVAL_S``."""

    return _env_seconds(
        "HYPERMESH_LEASE_OFFLINE_SWEEP_INTERVAL_S",
        DEFAULT_OFFLINE_SWEEP_INTERVAL_S,
        minimum=1.0,
    )


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _stale_window_s(store: HypermeshStore, tenant_id: uuid.UUID) -> int:
    store.reload_fleet_health_config(tenant_id)
    window = ensure_fleet_health_config(store, tenant_id).heartbeat_stale_s
    if not isinstance(window, int) or isinstance(window, bool) or window < 1:
        return DEFAULT_HEARTBEAT_STALE_S
    return window


def last_sign_of_life(lease: Lease, device: Device | None) -> datetime | None:
    """Latest of the host's last heartbeat and the lease's activation.

    None when the host has never sent a heartbeat. That host was never
    eligible for a lease start, so it is left to the existing paths.
    """

    if device is None or device.last_heartbeat_at is None:
        return None
    seen = _aware(device.last_heartbeat_at)
    if lease.activated_at is not None:
        seen = max(seen, _aware(lease.activated_at))
    return seen


def offline_deadline(
    lease: Lease,
    device: Device | None,
    *,
    stale_window_s: int,
    grace_s: float,
    started_at: datetime | None = None,
) -> datetime | None:
    """When a silent host's live lease fails. None means never on this pass."""

    seen = last_sign_of_life(lease, device)
    if seen is None:
        return None
    start = _aware(started_at or process_started_at())
    return max(seen, start) + timedelta(seconds=stale_window_s + grace_s)


async def fail_offline_leases_for_tenant(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    payment: PaymentClient | None,
    *,
    now: datetime | None = None,
) -> list[Lease]:
    """One pass for one tenant. Returns the leases this call failed."""

    moment = _aware(now or datetime.now(UTC))
    live = [
        lease
        for lease in store.leases_with_status(tenant_id, _WATCHED)
        if lease.device_id is not None
    ]
    if not live:
        return []
    devices = store.devices_for(tenant_id)
    window = _stale_window_s(store, tenant_id)
    grace = offline_grace_s()
    retry = offline_retry_s()
    started = _aware(process_started_at())
    failed: list[Lease] = []
    for lease in live:
        device = devices.get(lease.device_id)
        deadline = offline_deadline(
            lease, device, stale_window_s=window, grace_s=grace, started_at=started
        )
        host_offline = deadline is not None and moment >= deadline
        if lease.failed_at is None:
            if not host_offline:
                continue
            stamp = last_sign_of_life(lease, device)
            if stamp is None:
                continue
            from hypermesh_service.meter_forwarding import enabled_lease
            if enabled_lease(lease):
                from hypermesh_service.leases import revoke_tunnels_for_lease, revoke_lease_ticket, _enqueue_lease_stop
                revoke_tunnels_for_lease(store, tenant_id, lease.id)
                revoke_lease_ticket(store, tenant_id, lease.id)
                _enqueue_lease_stop(store, lease)
            from hypermesh_service.meter_gateway import drain
            try:
                await drain(store, lease)
            except HTTPException:
                logger.warning("Gateway count drain pending for lease %s", lease.id)
                continue
            won = store.claim_lease_transition(
                tenant_id,
                lease.id,
                expect_status=lease.status,
                failed_at=stamp,
            )
            if not won:
                # Another replica, or another failure or end path, got there first.
                continue
            reason = REASON_HOST_OFFLINE
            logger.warning(
                "lease %s host %s has not sent a heartbeat since %s; failing the lease",
                lease.id,
                lease.device_id,
                stamp.isoformat(),
            )
        else:
            # A failure is recorded but the lease is still live: whoever
            # recorded it has not finished. Finish it once the claim is old
            # enough, whether or not the host has come back.
            recorded = _aware(lease.failed_at)
            settle_by = max(recorded, started) + timedelta(seconds=window + grace + retry)
            if moment < settle_by:
                continue
            stamp = recorded
            reason = REASON_HOST_OFFLINE if host_offline else REASON_RECORDED_FAILURE
            logger.warning(
                "lease %s has an unsettled failure from %s; finishing it",
                lease.id,
                recorded.isoformat(),
            )
        try:
            result = await fail_lease(
                store, tenant_id, lease.id, reason=reason, payment=payment, failed_at=stamp)
        except HTTPException:
            logger.warning("Lease settlement pending for lease %s", lease.id)
            continue
        failed.append(result)
    return failed


SWEEP_LOCK = "lease-offline-sweep"


def _tenants(store: HypermeshStore) -> list[uuid.UUID]:
    return sorted(set(store.known_tenant_ids()), key=str)


async def fail_offline_leases(
    store: HypermeshStore,
    payment: PaymentClient | None,
    *,
    now: datetime | None = None,
) -> list[Lease]:
    """One pass over every persisted tenant.

    Each tenant is swept under a cross-replica advisory lock, so only one
    replica claims or finishes a lease at a time. The conditional claim
    still guards against the other failure and end paths.
    """

    failed: list[Lease] = []
    for tenant_id in _tenants(store):
        try:
            if not store.try_tenant_job_lock(tenant_id, SWEEP_LOCK):
                # Another replica is sweeping this tenant.
                continue
        except Exception:
            logger.exception("offline lease sweep lock failed for tenant %s", tenant_id)
            continue
        try:
            # Self-use has no payment callback to redeliver a failed start.
            # Reload durable reservations on every timer pass, across restarts.
            for lease in store.leases_with_status(tenant_id, frozenset({LeaseStatus.PAID, LeaseStatus.STARTING})):
                if not lease.self_use:
                    continue
                try:
                    await retry_self_use_start(store, lease, now=now)
                except Exception:
                    logger.exception("self-use start retry failed for lease %s", lease.id)
            failed.extend(
                await fail_offline_leases_for_tenant(store, tenant_id, payment, now=now)
            )
        except Exception:
            logger.exception("offline lease sweep failed for tenant %s", tenant_id)
        finally:
            store.release_tenant_job_lock(tenant_id, SWEEP_LOCK)
    return failed


async def run_lease_offline_loop(
    store: HypermeshStore,
    payment: PaymentClient | None,
    stop: asyncio.Event,
    *, blocked=None,
) -> None:
    """Timer inside hypermesh-service, same shape as the fleet-health loop."""

    from hypermesh_service.enrollment_guard import wait_for_guard

    while not stop.is_set():
        if not await wait_for_guard(blocked, stop):
            return
        try:
            await fail_offline_leases(store, payment)
        except Exception:
            logger.exception("offline lease sweep failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=offline_sweep_interval_s())
        except TimeoutError:
            continue
