"""Fleet health snapshots, staleness, and in-service alerts.

The authenticated heartbeat is the only health writer, and it writes its
own device. Thresholds live on hypermesh_fleet_health_config. Stale
heartbeats block new offers and new lease starts. A stale heartbeat alone
does not stop, preempt, end, or refund a live lease. A host that stays
silent past the offline grace period fails its live leases with the
standard host-failure refund; see ``lease_heartbeat_loss``.

Alert evaluation logs only open and resolved transitions.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, Request

from controlplane_identity.person_bind import groups_from_claims, roles_from_claims
from controlplane_identity.portal_controls import evaluate_portal_controls
from api.domain.operator.claims import permissions_from_claims
from controlplane_api.permissions import Permission

from hypermesh_service.domain.models import (
    AgentHealth,
    Device,
    DeviceHealth,
    DeviceHealthView,
    FleetAlert,
    FleetAlertKind,
    FleetAlertState,
    FleetHealthConfig,
    FleetHealthReport,
    HostBuildStatus,
    HostStatus,
    PortalTunnelStatus,
    PlaneRole,
    Tunnel,
    TunnelStatus,
    looks_like_site_machine_token,
)
from hypermesh_service.lab_pull_disk import held_pull_snapshot
from hypermesh_service.lease_auth import (
    DEVICE_SECRET_HEAD,
    GATEWAY_SECRET_HEAD,
    TENANT_CLAIM,
    TICKET_PREFIX,
    _exchange_jwt_claims,
    _tenant_session_claims,
)
from hypermesh_service.site_auth import bearer_secret
from hypermesh_service.store import HypermeshStore
from hypermesh_service.tenant import require_tenant_id

logger = logging.getLogger(__name__)

DEFAULT_HEARTBEAT_STALE_S = 180
DEFAULT_HANDSHAKE_STALE_S = 300
DEFAULT_SYNC_FAIL_S = 300
RECENT_ALERT_WINDOW = timedelta(hours=24)
FLEET_HEALTH_EVAL_INTERVAL_S = 30
LEASE_START_STALE = "device heartbeat is stale"
FLEET_HEALTH_AUTH_REQUIRED = "Fleet health auth required"
FLEET_HEALTH_FORBIDDEN = "Fleet health read is not allowed"
FLEET_HEALTH_PURPOSE_REQUIRED = "purpose service API key required"
FLEET_HEALTH_TENANT_MISMATCH = "token tenant must match X-Tenant-ID"

_NETWORK_ADMIN_PERMISSIONS = frozenset(
    {
        Permission.OPERATOR_CONSOLE.value,
        Permission.OPERATOR_SUPPORT.value,
    }
)


@dataclass(frozen=True, slots=True)
class FleetHealthAccess:
    """fleet_wide is the network-admin read. Otherwise host_org_id scopes the host."""

    fleet_wide: bool
    host_org_id: uuid.UUID | None


def refresh_fleet_reads(store: HypermeshStore, tenant_id: uuid.UUID) -> None:
    """Replace this process cache with the persist rows for one tenant."""

    store.reload_device_health(tenant_id)
    store.reload_fleet_alerts(tenant_id)
    store.reload_fleet_health_config(tenant_id)


def ensure_fleet_health_config(
    store: HypermeshStore, tenant_id: uuid.UUID
) -> FleetHealthConfig:
    bucket = store.fleet_health_config_for(tenant_id)
    existing = bucket.get(tenant_id)
    if existing is not None:
        return existing
    row = FleetHealthConfig(
        tenant_id=tenant_id,
        heartbeat_stale_s=DEFAULT_HEARTBEAT_STALE_S,
        handshake_stale_s=DEFAULT_HANDSHAKE_STALE_S,
        sync_fail_s=DEFAULT_SYNC_FAIL_S,
        expected_build_commit=None,
    )
    bucket[tenant_id] = row
    return row


def set_expected_build_commit(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    expected_build_commit: str | None,
) -> FleetHealthConfig:
    """Deploy path. Does not write a health row."""

    current = ensure_fleet_health_config(store, tenant_id)
    updated = current.model_copy(update={"expected_build_commit": expected_build_commit})
    store.fleet_health_config_for(tenant_id)[tenant_id] = updated
    return updated


def heartbeat_is_stale(
    last_heartbeat_at: datetime | None,
    heartbeat_stale_s: int,
    now: datetime,
) -> bool:
    """True only when a heartbeat exists and is older than the window.

    A missing heartbeat is not stale. Callers that already require a
    heartbeat keep that rule separately.
    """

    if last_heartbeat_at is None:
        return False
    seen = last_heartbeat_at
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=UTC)
    return (now - seen).total_seconds() > heartbeat_stale_s


def device_is_heartbeat_stale(
    store: HypermeshStore,
    device: Device,
    *,
    now: datetime | None = None,
) -> bool:
    store.reload_fleet_health_config(device.tenant_id)
    moment = now or datetime.now(UTC)
    config = ensure_fleet_health_config(store, device.tenant_id)
    return heartbeat_is_stale(device.last_heartbeat_at, config.heartbeat_stale_s, moment)


def reported_handshake_age(health: DeviceHealth | None, now: datetime) -> float | None:
    if health is None or health.handshake_age_s is None:
        return None
    elapsed = max(0.0, (now - _aware(health.received_at)).total_seconds())
    return float(health.handshake_age_s) + elapsed


def _tunnel_readiness(device, status, health, config, *, stale, now):
    if device.last_heartbeat_at is None:
        return "heartbeat_missing"
    if stale:
        return "heartbeat_stale"
    if status.tunnel_status is PortalTunnelStatus.REVOKED:
        return "tunnel_revoked"
    if status.tunnel_status is PortalTunnelStatus.NONE:
        return "tunnel_unallocated"
    if not status.tunnel_peer_set:
        return "peer_pending"
    if not status.tunnel_ack_applied:
        return "ack_pending"
    if health is not None:
        if health.last_sync_error_class:
            return "sync_failed"
    age = reported_handshake_age(health, now)
    if age is not None and age > config.handshake_stale_s:
        return "handshake_stale"
    return "ready"


def attach_host_health(
    store: HypermeshStore,
    device: Device,
    status: HostStatus,
    *,
    now: datetime | None = None,
) -> HostStatus:
    moment = now or datetime.now(UTC)
    config = ensure_fleet_health_config(store, device.tenant_id)
    health = store.device_health_for(device.tenant_id).get(device.id)
    stale = heartbeat_is_stale(device.last_heartbeat_at, config.heartbeat_stale_s, moment)
    build = None
    if (
        health is not None and device.last_heartbeat_at is not None and not stale
        and _aware(health.received_at) == _aware(device.last_heartbeat_at)
        and health.build_channel in ("test", "prod")
        and health.build_version and health.build_commit
        and health.build_number is not None and health.build_number > 0
    ):
        build = HostBuildStatus(channel=health.build_channel, version=health.build_version,
                                commit=health.build_commit, number=health.build_number)
    return status.model_copy(
        update={
            "stale": stale,
            "tunnel_readiness": _tunnel_readiness(device, status, health, config, stale=stale, now=moment),
            "health_received_at": health.received_at if health is not None else None,
            "host_build": build,
        }
    )


def record_device_health(
    store: HypermeshStore,
    device: Device,
    health: AgentHealth,
    now: datetime,
) -> DeviceHealth:
    """Upsert health for the authenticated device. Absent health does not call this."""

    row = heartbeat_health(store, device, health, now)
    store.device_health_for(device.tenant_id)[device.id] = row
    return row


def heartbeat_health(store: HypermeshStore, device: Device, health: AgentHealth, now: datetime) -> DeviceHealth:
    previous = store.device_health_for(device.tenant_id).get(device.id)
    error = health.last_sync_error_class
    if error:
        if (
            previous is not None
            and previous.last_sync_error_class
            and previous.sync_error_since is not None
        ):
            since = previous.sync_error_since
        else:
            since = now
    else:
        since = None
    return DeviceHealth(
        device_id=device.id,
        tenant_id=device.tenant_id,
        tunnel_state=health.tunnel_state,
        last_sync_at=health.last_sync_at,
        last_sync_error_class=error,
        last_sync_http_status=health.last_sync_http_status,
        handshake_age_s=health.handshake_age_s,
        wg_pid=health.wg_pid,
        wg_port=health.wg_port,
        lease_container_count=health.lease_container_count,
        build_commit=health.build_commit,
        certification_protocols=health.certification_protocols,
        build_version=health.build_version,
        build_number=health.build_number,
        build_channel=health.build_channel,
        disk_free_bytes=health.disk_free_bytes,
        model_cache_evictable_bytes=health.model_cache_evictable_bytes,
        model_cache_available_bytes=health.model_cache_available_bytes,
        model_cache_hashes=health.model_cache_hashes,
        received_at=now,
        sync_error_since=since,
    )


def _detail(text: str) -> str:
    return text[:256]


def _desired_alerts(
    device: Device,
    health: DeviceHealth | None,
    tunnel: Tunnel | None,
    config: FleetHealthConfig,
    now: datetime,
) -> dict[FleetAlertKind, str]:
    wanted: dict[FleetAlertKind, str] = {}
    if heartbeat_is_stale(device.last_heartbeat_at, config.heartbeat_stale_s, now):
        wanted[FleetAlertKind.HEARTBEAT_STALE] = _detail(
            f"last_heartbeat_at older than {config.heartbeat_stale_s}s"
        )
    allocated = tunnel is not None and tunnel.status is TunnelStatus.ALLOCATED
    if (
        allocated
        and health is not None
        and health.handshake_age_s is not None
        and health.handshake_age_s > config.handshake_stale_s
    ):
        wanted[FleetAlertKind.HANDSHAKE_STALE] = _detail(
            f"handshake_age_s={health.handshake_age_s}"
        )
    if (
        health is not None
        and health.last_sync_error_class
        and health.sync_error_since is not None
        and (now - _aware(health.sync_error_since)).total_seconds() > config.sync_fail_s
    ):
        wanted[FleetAlertKind.TUNNEL_SYNC_FAILING] = _detail(
            f"last_sync_error_class={health.last_sync_error_class}"
        )
    expected = (config.expected_build_commit or "").strip().lower()
    reported = (health.build_commit or "").strip().lower() if health is not None else ""
    if expected and reported and reported != expected:
        wanted[FleetAlertKind.BUILD_DRIFT] = _detail("build_commit differs from expected")
    return wanted


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def _reconcile_device_alerts(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    device_id: uuid.UUID,
    wanted: dict[FleetAlertKind, str],
    now: datetime,
) -> None:
    bucket = store.fleet_alerts_for(tenant_id)
    open_rows = {
        row.kind: row
        for row in bucket.values()
        if row.device_id == device_id and row.state is FleetAlertState.OPEN
    }
    for kind, detail in wanted.items():
        existing = open_rows.get(kind)
        if existing is not None:
            bucket[existing.id] = existing.model_copy(
                update={"last_seen": now, "detail": detail}
            )
            continue
        opened = FleetAlert(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            device_id=device_id,
            kind=kind,
            state=FleetAlertState.OPEN,
            first_seen=now,
            last_seen=now,
            resolved_at=None,
            detail=detail,
        )
        bucket[opened.id] = opened
        logger.info("fleet alert open device_id=%s kind=%s", device_id, kind.value)
    for kind, existing in open_rows.items():
        if kind in wanted:
            continue
        bucket[existing.id] = existing.model_copy(
            update={
                "state": FleetAlertState.RESOLVED,
                "resolved_at": now,
                "last_seen": now,
            }
        )
        logger.info("fleet alert resolved device_id=%s kind=%s", device_id, kind.value)


def evaluate_fleet_alerts(
    store: HypermeshStore,
    *,
    now: datetime | None = None,
) -> None:
    """Read the DB-backed store and open or resolve alerts. No lease writes."""

    from hypermesh_service.updates.freshness import host_update_status

    moment = now or datetime.now(UTC)
    tenant_ids = set(store.devices) | set(store.device_health) | set(store.fleet_alerts)
    for tenant_id in tenant_ids:
        refresh_fleet_reads(store, tenant_id)
        config = ensure_fleet_health_config(store, tenant_id)
        for device in list(store.devices_for(tenant_id).values()):
            health = store.device_health_for(tenant_id).get(device.id)
            tunnel = store.tunnel_for_device(tenant_id, device.id)
            wanted = _desired_alerts(device, health, tunnel, config, moment)
            update = host_update_status(store, health, now=moment)
            if device.enrolled and device.role is PlaneRole.HOST and update and update["update_overdue"]:
                wanted[FleetAlertKind.BUILD_DRIFT] = _detail(
                    f"Host update overdue on {update['channel']}: installed build "
                    f"{update['installed_build']}, available build {update['latest_build']}. "
                    "Check the updater and repair the installation if needed."
                )
            _reconcile_device_alerts(store, tenant_id, device.id, wanted, moment)


def fleet_health_report(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    access: FleetHealthAccess,
    *,
    now: datetime | None = None,
) -> FleetHealthReport:
    moment = now or datetime.now(UTC)
    refresh_fleet_reads(store, tenant_id)
    config = ensure_fleet_health_config(store, tenant_id)
    from hypermesh_service.updates.freshness import host_update_status

    devices: list[DeviceHealthView] = []
    allowed: set[uuid.UUID] = set()
    for device in store.devices_for(tenant_id).values():
        if not access.fleet_wide and device.host_org_id != access.host_org_id:
            continue
        allowed.add(device.id)
        health = store.device_health_for(tenant_id).get(device.id)
        held_count, held_reason = held_pull_snapshot(store, tenant_id, device.id)
        devices.append(
            DeviceHealthView(
                device_id=device.id,
                host_org_id=device.host_org_id,
                stale=heartbeat_is_stale(
                    device.last_heartbeat_at, config.heartbeat_stale_s, moment
                ),
                last_heartbeat_at=device.last_heartbeat_at,
                received_at=health.received_at if health is not None else None,
                tunnel_state=health.tunnel_state if health is not None else None,
                last_sync_at=health.last_sync_at if health is not None else None,
                last_sync_error_class=(
                    health.last_sync_error_class if health is not None else None
                ),
                last_sync_http_status=(
                    health.last_sync_http_status if health is not None else None
                ),
                handshake_age_s=health.handshake_age_s if health is not None else None,
                wg_pid=health.wg_pid if health is not None else None,
                wg_port=health.wg_port if health is not None else None,
                lease_container_count=(
                    health.lease_container_count if health is not None else None
                ),
                build_commit=health.build_commit if health is not None else None,
                disk_free_bytes=health.disk_free_bytes if health is not None else None,
                model_cache_evictable_bytes=(
                    health.model_cache_evictable_bytes if health is not None else None
                ),
                host_update=host_update_status(store, health, now=moment),
                held_pull_count=held_count,
                held_pull_reason=held_reason,
            )
        )
    devices.sort(key=lambda row: str(row.device_id))
    recent_after = moment - RECENT_ALERT_WINDOW
    alerts: list[FleetAlert] = []
    for alert in store.fleet_alerts_for(tenant_id).values():
        if alert.device_id not in allowed:
            continue
        if alert.state is FleetAlertState.OPEN:
            alerts.append(alert)
            continue
        resolved_at = alert.resolved_at
        if resolved_at is not None and _aware(resolved_at) >= recent_after:
            alerts.append(alert)
    alerts.sort(key=lambda row: (row.kind.value, row.first_seen, str(row.id)))
    return FleetHealthReport(devices=devices, alerts=alerts)


def _claimed_tenant(claims: dict) -> str | None:
    raw = claims.get(TENANT_CLAIM) or claims.get("tenant_id")
    if raw is None or str(raw).strip() == "":
        return None
    return str(raw)


def _host_org_from_claims(claims: dict) -> uuid.UUID | None:
    raw = claims.get("host_org_id")
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return uuid.UUID(str(raw))
    except ValueError:
        return None


def require_fleet_health_reader(request: Request) -> FleetHealthAccess:
    """Network admin reads the fleet. A host operator reads their org. Renters do not."""

    tenant_id = require_tenant_id(request)
    secret = bearer_secret(request)
    if (
        secret is None
        or looks_like_site_machine_token(secret)
        or secret.startswith((DEVICE_SECRET_HEAD, GATEWAY_SECRET_HEAD, TICKET_PREFIX))
    ):
        raise HTTPException(status_code=401, detail=FLEET_HEALTH_AUTH_REQUIRED)

    exchange = _exchange_jwt_claims(secret)
    if exchange is not None:
        purpose = str(exchange.get("purpose") or "").strip().lower()
        if purpose != "service":
            raise HTTPException(status_code=401, detail=FLEET_HEALTH_PURPOSE_REQUIRED)
        claimed = _claimed_tenant(exchange)
        if claimed is None or claimed != str(tenant_id):
            raise HTTPException(status_code=403, detail=FLEET_HEALTH_TENANT_MISMATCH)
        return FleetHealthAccess(fleet_wide=True, host_org_id=None)

    session = _tenant_session_claims(secret)
    if session is None:
        raise HTTPException(status_code=401, detail=FLEET_HEALTH_AUTH_REQUIRED)
    claimed = _claimed_tenant(session)
    if claimed is None or claimed != str(tenant_id):
        raise HTTPException(status_code=403, detail=FLEET_HEALTH_TENANT_MISMATCH)
    if _NETWORK_ADMIN_PERMISSIONS & permissions_from_claims(session):
        return FleetHealthAccess(fleet_wide=True, host_org_id=None)
    controls = evaluate_portal_controls(
        roles_from_claims(session),
        groups_from_claims(session),
    )
    if controls.can_see_host_status:
        return FleetHealthAccess(
            fleet_wide=False,
            host_org_id=_host_org_from_claims(session),
        )
    raise HTTPException(status_code=403, detail=FLEET_HEALTH_FORBIDDEN)


def heartbeat_metrics_snapshot(store: HypermeshStore) -> dict[str, tuple[float, float]]:
    """Device id to ``(last_heartbeat_unix, stale_after_seconds)``.

    Does not write the store. Age is computed later, at scrape time. A
    non-UUID device id is omitted by the publisher.
    """

    rows: dict[str, tuple[float, float]] = {}
    # Copy the buckets first. This runs on the event-loop thread; a concurrent
    # writer still raises, and the publisher keeps the previous snapshot.
    for tenant_id, devices in list(store.devices.items()):
        config = store.fleet_health_config.get(tenant_id, {}).get(tenant_id)
        window = config.heartbeat_stale_s if config is not None else DEFAULT_HEARTBEAT_STALE_S
        for device in list(devices.values()):
            if device.role is not PlaneRole.HOST or not device.enrolled:
                continue
            if device.last_heartbeat_at is None:
                continue
            seen = device.last_heartbeat_at
            if seen.tzinfo is None:
                seen = seen.replace(tzinfo=UTC)
            rows[str(device.id)] = (seen.timestamp(), float(window))
    return rows


def publish_heartbeat_metrics(store: HypermeshStore) -> None:
    """Copy last-heartbeat timestamps on this thread and publish them.

    A failure leaves the last published snapshot. It does not write zeros.
    """

    from controlplane_api.metrics import publish_heartbeat_snapshot

    try:
        heartbeats = heartbeat_metrics_snapshot(store)
    except Exception:
        logger.exception("heartbeat metrics snapshot failed")
        return
    publish_heartbeat_snapshot(heartbeats)


async def run_fleet_health_loop(store: HypermeshStore, stop: asyncio.Event, *, blocked=None, update_source=None, refresh_calibration=None) -> None:
    """Timer inside hypermesh-service. Thresholds stay in the database."""

    from hypermesh_service.enrollment_guard import wait_for_guard

    next_calibration = datetime.min.replace(tzinfo=UTC)
    while not stop.is_set():
        if not await wait_for_guard(blocked, stop):
            return
        if update_source is not None and hasattr(update_source, "channel_build"):
            from hypermesh_service.updates.freshness import refresh_channel_builds

            await refresh_channel_builds(store, update_source)
        try:
            evaluate_fleet_alerts(store)
        except Exception:
            logger.exception("fleet health evaluation failed")
        now = datetime.now(UTC)
        if refresh_calibration is not None and now >= next_calibration:
            next_calibration = now + timedelta(minutes=5)
            for tenant_id in list(store.devices):
                if stop.is_set():
                    return
                try:
                    await refresh_calibration(tenant_id, now)
                except Exception:
                    logger.exception("certification threshold calculation failed for tenant %s", tenant_id)
        publish_heartbeat_metrics(store)
        try:
            await asyncio.wait_for(stop.wait(), timeout=FLEET_HEALTH_EVAL_INTERVAL_S)
        except TimeoutError:
            continue
