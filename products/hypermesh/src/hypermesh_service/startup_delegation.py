"""Fixed TEST capacity contracts. All device and job state remains in the marketplace."""
import asyncio
from datetime import UTC, datetime, timedelta
import logging
import os
from uuid import UUID, uuid5

from fastapi import HTTPException
from sqlalchemy import select, text

from hypermesh_service.domain.models import Lease, LeaseKind, LeaseStatus, PlaneRole, MARKETPLACE_SELL_STATES, TunnelStatus
from hypermesh_service.startup_capacity import (
    HOST_SUBJECT, PRIMARY, SCOPES, TENANT, certified_catalog_ids_by_device,
    delegated_candidates, delegation_bindings, host_state, list_renter_host_devices,
)
from hypermesh_service.startup_lease import OWNER, database

RULE = "test-marketplace-delegation/v1"
SUBJECT = {"renter": OWNER, "control": UUID("b24cd3a7-1c56-5504-8f67-6aa93f6f21e4")}
LIVE = (LeaseStatus.PAID, LeaseStatus.STARTING, LeaseStatus.ACTIVE)
LOG = logging.getLogger(__name__)


def enabled():
    if os.getenv("PLANE_TEST_GATEWAY_DELEGATION") != RULE:
        return False
    try:
        database(os.environ)
    except (KeyError, ValueError):
        return False
    return os.getenv("PLANE_TEST_HOST_OWNER") == HOST_SUBJECT


def has_live_delegation(store):
    """Read persisted commitments, including those created by another replica."""
    from hypermesh_service.models import HypermeshLease
    from hypermesh_service.persist import MemoryPersistSession

    if isinstance(store._persist, MemoryPersistSession):
        return any(row.ruleset_version == RULE and row.status in LIVE
                   for row in store.leases_for(TENANT).values())
    with store._persist._session_factory() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id',:tid,true)"), {"tid": str(TENANT)})
        return db.scalar(select(select(HypermeshLease.id).where(
            HypermeshLease.tenant_id == TENANT,
            HypermeshLease.ruleset_version == RULE,
            HypermeshLease.status.in_(LIVE),
        ).exists()))


def recipients(store):
    with store._persist._session_factory() as db:
        bound = delegation_bindings(db, os.environ)
        allowed = set()
        for name, scope in SCOPES.items():
            if scope not in bound:
                continue
            db.execute(text("SELECT set_config('app.current_tenant_id',:tid,true)"), {"tid": str(scope.tenant)})
            if db.scalar(text("""
                SELECT 1 FROM identity_org_memberships m
                JOIN users u ON u.tenant_id=m.tenant_id AND u.id=m.user_id
                WHERE m.tenant_id=:tenant AND m.organization_id=:org AND m.user_id=:person
                  AND m.active AND m.can_purchase IS FALSE AND u.is_active AND u.deleted_at IS NULL
                  AND u.keycloak_sub=:subject
            """), dict(tenant=scope.tenant, org=scope.organization, person=SUBJECT[name],
                       subject=str(SUBJECT[name]))):
                allowed.add(scope)
        return allowed


def contract(name, device, now):
    scope = SCOPES[name]
    start = now.replace(minute=0, second=0, microsecond=0)
    # One grant per beneficiary per UTC hour, including concurrent/replayed sweeps.
    identifier = uuid5(TENANT, f"{RULE}/{name}/{start.isoformat()}")
    return Lease(
        id=identifier, tenant_id=TENANT, host_org_id=PRIMARY, device_id=device,
        renter_user_id=SUBJECT[name], renter_organization_id=scope.organization,
        kind=LeaseKind.P2_LOADED_MODEL, class_id=scope.hardware.value, catalog_id=scope.catalog,
        status=LeaseStatus.PAID, reserved_hours=1, gross_cents=0, created_at=now,
        contract_id=uuid5(identifier, str(device)), contract_until=start + timedelta(hours=1),
        ruleset_version=RULE, creation_intent={"state": "confirmed", "delegation": name},
    )


def beneficiary(lease):
    """A request or an organization id alone cannot designate a delegated lease."""
    name = (lease.creation_intent or {}).get("delegation")
    if name not in SCOPES or not lease.device_id or lease.ruleset_version != RULE:
        return None
    expected = contract(name, lease.device_id, lease.created_at)
    fields = ("id", "tenant_id", "host_org_id", "renter_user_id", "renter_organization_id",
              "kind", "class_id", "catalog_id", "reserved_hours", "gross_cents", "contract_id",
              "contract_until", "billing_record_id", "purpose", "self_use", "accounting_backend")
    if all(getattr(lease, key) == getattr(expected, key) for key in fields):
        return SCOPES[name]
    return None


def _sync_recovering(store, lease, device, now):
    """Only retain the reservation. A failed sync never authorizes a ticket."""
    from hypermesh_service.fleet_health import ensure_fleet_health_config, reported_handshake_age

    health = store.device_health_for(TENANT).get(device.id)
    if (not health or health.last_sync_error_class != "http_5xx"
            or health.last_sync_http_status not in (502, 503, 504)
            or not health.sync_error_since or health.sync_error_since > health.received_at):
        return False
    config = ensure_fleet_health_config(store, TENANT)
    age = reported_handshake_age(health, now)
    if (age is None or not 0 <= age <= config.handshake_stale_s
            or now >= health.sync_error_since + timedelta(seconds=config.sync_fail_s)):
        return False
    peer = store.tunnel_for_device(TENANT, device.id)
    gateway = store.primary_gateway(TENANT)
    return bool(peer and peer.lease_id == lease.id and peer.status == TunnelStatus.ALLOCATED
                and peer.ack_applied and (peer.peer_public_key or "").strip()
                and not peer.revoked_at and (not peer.expires_at or peer.expires_at > now)
                and gateway and peer.assigned_gateway_id == gateway.id)


def still_eligible(store, lease, bound, certified, now, *, require_tunnel=False, retaining=False):
    from hypermesh_service.host_certification import device_available_to_schedule
    from hypermesh_service.updates.freshness import host_update_overdue

    scope = beneficiary(lease)
    if scope is None or scope not in bound or lease.contract_until <= now or lease.failed_at or lease.close_requested_at:
        return False
    device = store.devices_with_current_health(TENANT).get(lease.device_id)
    # Another Host may have heartbeated while the previous reservation awaited SQL.
    now = max(now, datetime.now(UTC))
    if lease.contract_until <= now:
        return False
    entry = store.catalog_for(TENANT).get(scope.catalog)
    waiting = not require_tunnel and lease.status in (LeaseStatus.PAID, LeaseStatus.STARTING)
    if not (device and device.tenant_id == TENANT and device.host_org_id == PRIMARY
                and device.role == PlaneRole.HOST and not device.archived_at and not device.reboot_required and not device.selling_held
                and device.class_id == scope.hardware and entry and entry.tenant_id == TENANT and entry.certified
                and entry.class_id == scope.hardware and scope.catalog in certified.get(device.id, ())
                and device.sell_state in MARKETPLACE_SELL_STATES
                and device_available_to_schedule(device) and not host_update_overdue(store, device)):
        return False
    state = host_state(store, device, now, current=lease.id)
    if state != "tunnel_pending":
        return state == "candidate"
    if waiting:
        return True
    return (retaining and not require_tunnel and lease.status == LeaseStatus.ACTIVE
            and _sync_recovering(store, lease, device, now))


def recipient_keys(request, store, scope):
    from hypermesh_service.api_keys import scoped_discovery

    _, _, active = scoped_discovery(request, store, scope.tenant)
    return sorted({key.fingerprint for key in active if key.tenant_id == scope.tenant
                   and key.organization_id == scope.organization and key.kind == "renter"})


async def authorized(store, lease, now):
    """Recheck the grant at activation and before distributing an active ticket."""
    if not enabled() or lease.status not in (LeaseStatus.STARTING, LeaseStatus.ACTIVE):
        return False
    # Evaluate readiness once against the same device, health and observation time.
    if not still_eligible(store, lease, recipients(store), certified_catalog_ids_by_device(store, TENANT),
                          now, require_tunnel=True):
        return False
    peer = store.tunnel_for_lease(TENANT, lease.id)
    gateway = store.primary_gateway(TENANT)
    if (not peer or not peer.ack_applied or peer.status != TunnelStatus.ALLOCATED
            or peer.device_id != lease.device_id or not gateway or peer.assigned_gateway_id != gateway.id):
        return False
    return await owns(store, lease)


async def owns(store, lease):
    authority = store.shared_capacity
    if not authority or not authority.covers(lease):
        return False
    try:
        await authority.require_reservation(lease)
    except HTTPException as exc:
        if exc.status_code == 409:
            return False
        raise
    return True


async def maintain(store, lease, bound, certified, now):
    from hypermesh_service.leases import (
        _enqueue_lease_start, _start_authorized_lease, fail_lease, maybe_activate_lease,
    )

    authority = store.shared_capacity
    if (not authority or not authority.covers(lease)
            or not still_eligible(store, lease, bound, certified, now, retaining=True)
            or (lease.status != LeaseStatus.PAID and not await owns(store, lease))):
        await fail_lease(store, TENANT, lease.id, reason="test_delegation_closed",
                         stop_before_settlement=lease.status != LeaseStatus.PAID)
        return
    if lease.status == LeaseStatus.PAID:
        await authority.reserve(lease)
        await _start_authorized_lease(store, lease, None)
        return
    if lease.status == LeaseStatus.STARTING:
        if store.lease_start_job(TENANT, lease.id) is None:
            _enqueue_lease_start(store, lease)
        await maybe_activate_lease(store, TENANT, lease.id)


async def reconcile(store, *, on_demand=False):
    if os.getenv("HYPERMESH_DEPLOYMENT_TIER") != "test" or not os.getenv("PLANE_TEST_MARKETPLACE_FIXTURE"):
        return
    if not store.try_tenant_job_lock(TENANT, RULE):
        return
    try:
        # The 15-second sweep cannot create grants outside the nightly hour.
        # Avoid blocking HTTP on full placement reads when nothing needs maintenance.
        maintenance_only = not on_demand and datetime.now(UTC).hour != 6
        if maintenance_only and not await asyncio.to_thread(has_live_delegation, store):
            return
        bound = await asyncio.to_thread(recipients, store) if enabled() else set()
        if on_demand and (bound != set(SCOPES.values()) or store.shared_capacity is None):
            raise RuntimeError("Both TEST recipients and shared capacity are required")
        store.reload_host_eligibility(TENANT)
        leases = store.leases_for(TENANT)
        certified = certified_catalog_ids_by_device(store, TENANT)
        now = datetime.now(UTC)
        # Leave enough of this fixed UTC hour for activation and catalog polling.
        if on_demand and now.minute >= 50:
            raise RuntimeError("Insufficient time before TEST contract expiry")
        busy = set()
        for row in list(leases.values()):
            if row.ruleset_version == RULE and row.status in LIVE:
                busy.add(row.catalog_id)
                if on_demand:
                    continue  # Only the running owner maintains or ends contracts.
                try:
                    await maintain(store, row, bound, certified, now)
                except Exception:
                    LOG.warning("TEST delegation reconciliation pending for %s", row.id)
        # Only the 06:11 UTC startup nightly needs both free delegations.
        # Existing commitments are always maintained above.
        if not on_demand and now.hour != 6:
            return
        for name, scope in SCOPES.items():
            if scope not in bound or scope.catalog in busy or store.shared_capacity is None:
                continue
            eligible = {d.id for d in list_renter_host_devices(store, TENANT, scope.catalog)}
            devices = store.devices_with_current_health(TENANT)
            observed = datetime.now(UTC)
            if observed.hour != now.hour or observed.date() != now.date() or (on_demand and observed.minute >= 50):
                break
            for device in delegated_candidates(store, scope, bound, eligible, certified, observed, devices):
                row = contract(name, device, observed)
                if row.id in leases or not store.shared_capacity.covers(row):
                    continue
                if store.add_lease_unless_lab_reserved(row):
                    if not on_demand:
                        await maintain(store, row, bound, certified, now)
                    break
        return True
    finally:
        store.release_tenant_job_lock(TENANT, RULE)
