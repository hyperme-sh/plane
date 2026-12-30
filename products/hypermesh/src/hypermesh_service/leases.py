"""Lease state machine and payout record. Two kinds stay distinct."""

from __future__ import annotations

import uuid
import os
import asyncio
from contextlib import asynccontextmanager
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from contextlib import nullcontext

from fastapi import HTTPException
from hypermesh_service.updates.freshness import host_update_overdue
from hypermesh_service.transactional_events import write_transition, transition
from controlplane_events.payloads.payment_events import PaymentSucceededPayload

from controlplane_api.metrics import begin_host_selection, note_host_selection, record_lease

from hypermesh_service.domain.models import (
    placement_blocked,
    owner_closure_pending,
    CertJob,
    Device,
    IssuedTicket,
    JobKind,
    JobStatus,
    LEASE_START_RUNTIME,
    Lease,
    LeaseAuditEvent,
    LeaseCreate,
    LeaseKind,
    LeaseStatus,
    LoadedInstanceState,
    P1_NO_BOX,
    P2_NOTHING_CERTIFIED,
    PathBState,
    PlaneRole,
    offers_model_lease,
    PublicNode,
    RenterHost,
    SellState,
    Tunnel,
    TunnelStatus,
)
from hypermesh_service.receipt_provenance import LEASE_RULESET_VERSION, throughput_version
from hypermesh_service.seed import CATALOG_LLAMA_8B
from hypermesh_service.fleet_health import LEASE_START_STALE, device_is_heartbeat_stale
from hypermesh_service.experimental_classes import (
    HALO_VULKAN_CATALOG, HALO_VULKAN_CLASS_ID, HALO_VULKAN_PROFILE,
    halo_vulkan_test_enabled, require_halo_capacity, require_halo_vulkan_scope,
)
from hypermesh_service.heartbeat_grace import (
    HostUnavailableTransient,
    await_grace_window,
    retry_after_s,
    should_wait_for_heartbeat,
)

from hypermesh_service.events import (
    INSTANCE_CHECK_FAILED_V1,
    LEASE_ENDED_V1,
    LEASE_FAILED_V1,
    LEASE_STARTED_V1,
)
from hypermesh_service.contract_client import (
    AiuditorCallError,
    ContractClient,
    resolve_contract_client,
    misconfigured_contract_code,
)
from hypermesh_service.payment_client import PaymentClient, lease_amount_cents
from hypermesh_service.persist import PROVISIONAL_CLAIM_SECONDS, PROVISIONAL_CLAIMS_PER_RENTER
from hypermesh_service.store import HypermeshStore
from hypermesh_ticket import (
    TICKET_PURPOSE_RENTER,
    TICKET_STATUS_ACTIVE,
    TicketClaims,
    normalize_ticket_purpose,
    purpose_from_authorization,
)
from hypermesh_service.tunnels import (
    allocate_tunnel,
    revoke_tunnels_for_device,
    revoke_tunnels_for_lease,
)

CODE_CATALOG_UNCERTIFIED = "catalog_uncertified"
CODE_CATALOG_RATE_MISSING = "catalog_rate_missing"
CODE_NO_ELIGIBLE_HOST = "no_eligible_host"
CODE_LEASE_PRICE_MISSING = "lease_price_missing"
CODE_LEASE_CREATE_FAILED = "lease_create_failed"

HOST_PRECONDITION_CODES = {
    P2_NOTHING_CERTIFIED: CODE_NO_ELIGIBLE_HOST,
    P1_NO_BOX: CODE_NO_ELIGIBLE_HOST,
}


async def _publish_lease_boundary(
    store: HypermeshStore,
    *,
    tenant_id: uuid.UUID,
    event_type: str,
    payload: dict,
) -> None:
    """Drop cached listings after the committed lease transition.

    Other replicas keep their copy until the TTL, which is at most 15s.
    The Prometheus metrics branch rebases onto this helper and
    records a lease counter beside each call.
    """

    from hypermesh_service.read_cache import apply_bus_event

    cache = store.read_cache
    if cache is not None:
        apply_bus_event(cache, event_type, tenant_id)


class LeasePrecondition(Exception):
    """Expected checkout refusal. ``detail`` is a stable sentence, not an exception."""

    def __init__(self, status_code: int, code: str, detail: str) -> None:
        self.status_code = status_code
        self.code = code
        self.detail = detail
        super().__init__(code)


logger = logging.getLogger(__name__)

def refuse_uncertified_catalog(entry: object) -> None:
    """Bench certification and a positive rate, before placement or payment."""

    if not getattr(entry, "certified", False):
        raise LeasePrecondition(
            409,
            CODE_CATALOG_UNCERTIFIED,
            "catalog row is not certified",
        )
    rate = getattr(entry, "tokens_per_sec", None)
    if not isinstance(rate, (int, float)) or isinstance(rate, bool) or rate <= 0:
        raise LeasePrecondition(
            409,
            CODE_CATALOG_RATE_MISSING,
            "catalog rate is not certified",
        )


LEASE_START_NOT_MODEL = "host_type cannot start a model lease"
_AUDIT_REASON_MAX = 120
_AUDIT_FORBIDDEN = ("prompt", "message", "messages", "completion", "content")


def _safe_audit_reason(reason: str | None) -> str | None:
    if reason is None:
        return None
    text = reason.strip()
    if not text:
        return None
    if any(token in text.lower() for token in _AUDIT_FORBIDDEN):
        return None
    return text[:_AUDIT_REASON_MAX]


def record_lease_audit(
    store: HypermeshStore,
    lease: Lease,
    *,
    reason: str | None = None,
    now: datetime | None = None,
) -> LeaseAuditEvent:
    """Append a customer-exportable status row. No prompt body."""

    event = LeaseAuditEvent(
        id=uuid.uuid4(),
        tenant_id=lease.tenant_id,
        lease_id=lease.id,
        status=lease.status,
        kind=lease.kind,
        class_id=lease.class_id,
        catalog_id=lease.catalog_id,
        recorded_at=now if now is not None else datetime.now(UTC),
        reason=_safe_audit_reason(reason),
    )
    store.lease_audit_for(lease.tenant_id)[event.id] = event
    return event


def export_lease_audit(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    lease_id: uuid.UUID | None = None,
) -> list[dict[str, str]]:
    rows = list(store.lease_audit_for(tenant_id).values())
    if lease_id is not None:
        rows = [row for row in rows if row.lease_id == lease_id]
    rows.sort(key=lambda row: row.recorded_at)
    return [row.as_export() for row in rows]


def _device_matches_p1(device: Device, class_id: str) -> bool:
    return (
        device.class_id == class_id
        and device.path_b_state is PathBState.GREEN
        and device.enrolled
    )


def _device_matches_p2(device: Device, catalog_id: str) -> bool:
    return (
        device.loaded_catalog_id == catalog_id
        and device.path_b_state is PathBState.GREEN
        and device.loaded_instance_state is LoadedInstanceState.GREEN
        and device.enrolled
    )


# Weights plus KV headroom after the class OS reserve. Same rule as the
# crawler class-fit check. Memory comes from the hardware class row.
_GIB = 1024**3
_KV_HEADROOM_GB = 1.5
_OS_RESERVE_GB = {
    "nx-volume": 2.0,
    "agx-large": 4.0,
    "thor": 6.0,
    HALO_VULKAN_CLASS_ID: 16.0,
}


def _weights_fit_class_memory(
    store: HypermeshStore, device: Device, size_bytes: int | None
) -> bool:
    """True when the weight plus KV headroom fits the class after OS reserve."""

    if size_bytes is None:
        return False
    reserve = _OS_RESERVE_GB.get(device.class_id)
    hardware = store.classes_for(device.tenant_id).get(device.class_id)
    if reserve is None or hardware is None:
        return False
    usable = max(0.0, float(hardware.memory_gb) - reserve)
    needed = (max(size_bytes, 0) / _GIB) + _KV_HEADROOM_GB
    return needed <= usable + 1e-9


def _catalog_fit_failure(store: HypermeshStore, device: Device, catalog_id: str) -> str | None:
    """Memory and the lab_pull disk gate. Unknown size or free space does not fit."""

    from hypermesh_service.lab_pull_disk import (
        catalog_size_bytes,
        lab_pull_skip_reason,
        reported_disk_space,
    )

    size = catalog_size_bytes(store, device.tenant_id, catalog_id)
    if size is None:
        return "catalog_size_missing"
    if store.classes_for(device.tenant_id).get(device.class_id) is None:
        return "hardware_class_missing"
    if not _weights_fit_class_memory(store, device, size):
        return "class_memory_insufficient"
    free, evictable = reported_disk_space(store, device)
    health = store.device_health_for(device.tenant_id).get(device.id)
    catalog = store.catalog_for(device.tenant_id).get(catalog_id)
    if (health is not None and catalog is not None and catalog.file_hash
            and catalog.file_hash in (health.model_cache_hashes or [])):
        return None  # No new disk allocation; the host re-verifies before use.
    if (health is not None
            and health.model_cache_available_bytes is not None
            and size > health.model_cache_available_bytes):
        return "model_cache_quota_insufficient"
    return lab_pull_skip_reason(
            disk_free_bytes=free,
            model_cache_evictable_bytes=evictable,
            model_size_bytes=size,
    )



def _catalog_fits_device(store: HypermeshStore, device: Device, catalog_id: str) -> bool:
    return _catalog_fit_failure(store, device, catalog_id) is None


def _cold_catalog_match(store: HypermeshStore, device: Device, catalog_id: str) -> bool:
    """Nothing loaded, but the box is certified and can pull this model."""

    return (
        device.enrolled
        and device.path_b_state is PathBState.GREEN
        and _catalog_fits_device(store, device, catalog_id)
    )


def _renter_host_posture(device: Device) -> bool:
    """Path B green, loaded instance green and enrolled, after posture checks."""

    return (
        device.path_b_state is PathBState.GREEN
        and device.loaded_instance_state is LoadedInstanceState.GREEN
        and device.enrolled
    )


def _compact_cert_pending(
    store: HypermeshStore, tenant_id: uuid.UUID, device_id: uuid.UUID
) -> bool:
    """True while compact-cert is queued and has not passed or failed."""

    return any(
        job.device_id == device_id
        and job.kind is JobKind.COMPACT_CERT
        and job.status is JobStatus.PENDING
        for job in store.jobs_for(tenant_id).values()
    )


def list_renter_host_devices(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    catalog_id: str | None = None,
    *,
    self_use_device_id: uuid.UUID | None = None,
    exclusion_report: dict[str, str] | None = None,
    include_stale: bool = False,
    include_leased: bool = False,
    allow_halo_vulkan: bool = False,
    private_owner_device: uuid.UUID | None = None,
) -> list[Device]:
    """Host-role boxes a renter may choose.

    A catalog bind lists a selling host with a fresh heartbeat that is not
    on schedule hold and not already leased, when it can fit the model.
    A host already loaded green for that catalog still matches and sorts
    first. path_b green is the stored cert. A pending compact-cert still
    keeps the box out, including a supervisor that just reported model.
    ``include_stale`` keeps a heartbeat-stale box in the candidate list so a
    grace wait can re-read it. It does not make that box eligible.
    ``include_leased`` keeps a box that already has a live lease so the
    caller can return that conflict. The renter list leaves it out.
    """

    from hypermesh_service.host_certification import device_available_to_schedule

    store.reload_host_eligibility(tenant_id)
    chosen = (catalog_id or "").strip() or None
    out: list[Device] = []
    excluded: dict[str, str] = {}
    reserved = store.reserved_lab_devices(tenant_id)
    for device in store.devices_for(tenant_id).values():
        reason = None
        if chosen == HALO_VULKAN_CATALOG and device.class_id != HALO_VULKAN_CLASS_ID:
            reason = "catalog_class_mismatch"
        elif device.class_id == HALO_VULKAN_CLASS_ID and (
                not allow_halo_vulkan or chosen != HALO_VULKAN_CATALOG or not halo_vulkan_test_enabled()):
            reason = "test_self_use_only"
        elif device.id in reserved:
            # A lab host assigned to a private validation is not rentable.
            reason = "private_lab_reserved"
        elif device.role is not PlaneRole.HOST:
            reason = "not_host_role"
        elif device.reboot_required:
            reason = "reboot_required"
        elif device.private_host and device.id != self_use_device_id:
            reason = "not_selling"  # Keep the owner choice out of renter diagnostics.
        elif device.selling_held:
            reason = "selling_hold"
        elif device.sell_state is not SellState.SELLING and not (
                device.id == private_owner_device and device.sell_state is SellState.NA):
            reason = "not_selling"
        elif not device_available_to_schedule(device):
            reason = "owner_closure_draining" if owner_closure_pending(device) else "not_model_host"
        elif not include_stale and device_is_heartbeat_stale(store, device):
            reason = "heartbeat_stale"
        elif host_update_overdue(store, device):
            reason = "host_update_overdue"
        elif _compact_cert_pending(store, tenant_id, device.id):
            reason = "compact_cert_pending"
        elif chosen is not None:
            if not include_leased and store.active_lease_on_device(tenant_id, device.id) is not None:
                reason = "live_lease"
            elif not _device_matches_p2(device, chosen):
                if not device.enrolled:
                    reason = "not_enrolled"
                elif device.path_b_state is not PathBState.GREEN:
                    reason = "certification_not_green"
                else:
                    reason = _catalog_fit_failure(store, device, chosen)
        elif not _renter_host_posture(device):
            reason = "not_certified_or_enrolled"
        if reason is not None:
            excluded[str(device.id)] = reason
        else:
            out.append(device)
    if exclusion_report is not None:
        exclusion_report.update(excluded)
    if not out:
        logger.info(
            "renter host eligibility empty tenant=%s catalog=%s excluded=%s",
            tenant_id, chosen, excluded,
        )
    if chosen is not None:
        out.sort(key=lambda device: 0 if _device_matches_p2(device, chosen) else 1)
    return out


def renter_public_label(device: Device) -> str:
    return f"{device.class_id} {str(device.id)[:8]}"


def to_renter_host(
    device: Device, certified_catalog_ids: list[str] | None = None
) -> RenterHost:
    return RenterHost(
        device_id=device.id,
        public_label=renter_public_label(device),
        class_id=device.class_id,
        certified=device.path_b_state is PathBState.GREEN,
        online=device.enrolled and device.last_heartbeat_at is not None,
        sell_state=device.sell_state,
        certified_catalog_ids=list(certified_catalog_ids or []),
    )


def to_public_node(device: Device) -> PublicNode:
    return PublicNode(
        public_label=renter_public_label(device),
        class_id=device.class_id,
        certified=device.path_b_state is PathBState.GREEN,
        online=device.enrolled and device.last_heartbeat_at is not None,
        selling=device.sell_state is SellState.SELLING,
    )


def list_public_nodes(store: HypermeshStore, tenant_id: uuid.UUID) -> list[PublicNode]:
    """Hosts that have checked in. Not the seed row, and not the renter chooser.

    The marketplace seed inserts a fixed device id so tests and the enroll
    harness have a row to mint against. That row is not a box until the agent
    heartbeats. Listing it makes a second public host next to the real enroll.
    """

    public_ids = {
        row.id for row in store.classes_for(tenant_id).values() if row.public_sku
    }
    out: list[PublicNode] = []
    for device in store.devices_for(tenant_id).values():
        if device.role is not PlaneRole.HOST or device.private_host:
            continue
        if not offers_model_lease(getattr(device, "host_type", None)):
            continue
        if not device.enrolled:
            continue
        if device.last_heartbeat_at is None:
            continue
        if device.class_id not in public_ids:
            continue
        out.append(to_public_node(device))
    return out


def _placement_matches(
    store: HypermeshStore, tenant_id: uuid.UUID, body: LeaseCreate, *,
    private_owner_device: uuid.UUID | None = None,
) -> list[Device]:
    """Hosts that match the lease, ignoring heartbeat freshness.

    A bound ``device_id`` still uses the renter list and is not replaced
    by a different box. Freshness is applied by the caller.
    """

    from hypermesh_service.host_certification import device_available_to_schedule

    # No production protection verifier/approval registry exists yet. Recognize
    # requirements explicitly and reject before any payment or job is created.
    # Neither Path A declarations nor host diagnostics grant this authority.
    if body.protection_requirements:
        raise HTTPException(status_code=409, detail={
            "code": "protection_qualification_unavailable",
            "required_modes": [str(mode) for mode in body.protection_requirements],
        })

    if body.device_id is not None:
        return [
            device
            for device in list_renter_host_devices(
                store,
                tenant_id,
                body.catalog_id,
                self_use_device_id=body.device_id if body.self_use else None,
                include_stale=True,
                include_leased=True,
                allow_halo_vulkan=body.self_use,
                private_owner_device=private_owner_device,
            )
            if device.id == body.device_id
        ]
    reserved = store.reserved_lab_devices(tenant_id)
    devices = [
        device for device in store.devices_for(tenant_id).values() if not device.private_host
        if device.id not in reserved and not device.selling_held and device.class_id != HALO_VULKAN_CLASS_ID
        and device.sell_state is not SellState.PAUSED and not host_update_overdue(store, device)
    ]
    if body.kind is LeaseKind.P1_HARDWARE:
        assert body.class_id is not None
        return [
            device
            for device in devices
            if _device_matches_p1(device, body.class_id)
            and device_available_to_schedule(device)
        ]
    assert body.catalog_id is not None
    return [
        device
        for device in devices
        if _device_matches_p2(device, body.catalog_id)
        and device_available_to_schedule(device)
    ]


def _no_placement(body: LeaseCreate) -> HTTPException:
    if body.device_id is not None or body.kind is not LeaseKind.P1_HARDWARE:
        return HTTPException(status_code=409, detail=P2_NOTHING_CERTIFIED)
    return HTTPException(status_code=409, detail=P1_NO_BOX)


def _fresh_matches(store: HypermeshStore, devices: list[Device]) -> list[Device]:
    return [device for device in devices if not device_is_heartbeat_stale(store, device)]


def _open_for_placement(
    store: HypermeshStore, tenant_id: uuid.UUID, devices: list[Device]
) -> list[Device]:
    return [
        device
        for device in devices
        if store.active_lease_on_device(tenant_id, device.id) is None
    ]


def pick_device(store: HypermeshStore, tenant_id: uuid.UUID, body: LeaseCreate) -> Device:
    """Immediate eligibility. A stale host is not selected.

    Request paths use ``pick_device_with_grace``, which may wait first.
    This function does not wait and does not change match order.
    """

    begin_host_selection()
    matches = _placement_matches(store, tenant_id, body)
    fresh = _fresh_matches(store, matches)
    if not fresh and any(device_is_heartbeat_stale(store, device) for device in matches):
        note_host_selection("grace_wait")
    if not fresh:
        raise _no_placement(body)
    return fresh[0]


def _raise_if_still_stale(
    store: HypermeshStore, body: LeaseCreate, matches: list[Device]
) -> Device:
    fresh = _fresh_matches(store, matches)
    if fresh:
        return fresh[0]
    if any(device_is_heartbeat_stale(store, device) for device in matches):
        raise HostUnavailableTransient(retry_after_s())
    raise _no_placement(body)


async def pick_device_with_grace(
    store: HypermeshStore, tenant_id: uuid.UUID, body: LeaseCreate, *,
    private_owner_device: uuid.UUID | None = None,
) -> Device:
    """Wait out one missed beat, then apply the same eligibility rule.

    A live lease is still a 409 and is not turned into a transient 503.
    After the wait, a host that is still heartbeat-stale is not selected.
    """

    begin_host_selection()
    matches = _placement_matches(store, tenant_id, body, private_owner_device=private_owner_device)
    fresh = _fresh_matches(store, matches)
    if fresh:
        return fresh[0]
    stale = [device for device in matches if device_is_heartbeat_stale(store, device)]
    open_stale = _open_for_placement(store, tenant_id, stale)
    if stale and not open_stale:
        raise HTTPException(status_code=409, detail="Device already has a live lease")
    if open_stale and any(should_wait_for_heartbeat(store, device) for device in open_stale):
        note_host_selection("grace_wait")
        await await_grace_window(store, tenant_id, [device.id for device in open_stale])
        matches = _placement_matches(store, tenant_id, body, private_owner_device=private_owner_device)
    return _raise_if_still_stale(store, body, matches)


def window_not_green(device: Device | None) -> bool:
    """path_b_state is not green or loaded_instance_state is not green."""

    if device is None:
        return True
    return (
        device.path_b_state is not PathBState.GREEN
        or device.loaded_instance_state is not LoadedInstanceState.GREEN
    )


def delivered_gross_cents(lease: Lease, *, now: datetime) -> int:
    """Charged remainder for time already delivered. Whole minutes only.

    ``gross_cents`` is the reserved window. Elapsed time is floored to a
    minute so a close in the same minute as activation refunds the row.
    A finished window keeps the full gross.
    """

    gross = lease.gross_cents if lease.gross_cents is not None else 0
    if gross <= 0 or lease.activated_at is None or lease.reserved_hours <= 0:
        return 0
    start = lease.activated_at
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    clock = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    if lease.contract_until is not None:
        deadline = lease.contract_until
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=UTC)
        clock = min(clock, deadline)
    elapsed_minutes = int((clock - start).total_seconds() // 60)
    if elapsed_minutes <= 0:
        return 0
    window_minutes = lease.reserved_hours * 60
    if elapsed_minutes >= window_minutes:
        return gross
    return (gross * elapsed_minutes) // window_minutes


def failure_amounts(lease: Lease, failed_at: datetime | None) -> dict[str, int | str]:
    from hypermesh_service.domain.lease_pricing import failure_charge

    reserved = lease.gross_cents or 0
    used = 0
    if failed_at is not None and lease.activated_at is not None:
        if lease.contract_until is not None:
            failed_at = min(failed_at, lease.contract_until)
        used = max(0, int((failed_at - lease.activated_at).total_seconds()))
    delivered, owed = failure_charge(reserved, int(lease.reserved_hours * 3600), used)
    return {"lease_id": str(lease.id), "reserved_cents": reserved,
            "delivered_cents": delivered, "refund_cents": reserved - delivered,
            "host_owed_seconds": owed}


async def uncharge_undelivered_remainder(
    store: HypermeshStore,
    lease: Lease,
    payment: PaymentClient | None,
) -> dict | None:
    """Same billing row. Money stays in payment provider. No new event names.

    A recorded ``failed_at`` is the detection time. The settle call carries
    that timestamp, bounded by the contract deadline, even if the box has
    since gone green again. The raw detection timestamp remains in the lease.
    """

    from hypermesh_service.meter_forwarding import enabled_lease, finish
    if enabled_lease(lease):
        return await finish(store, lease)
    if lease.accounting_backend is not None and lease.accounting_ref is None:
        accounting = getattr(store, 'accounting', None)
        if accounting is None:
            raise HTTPException(503, 'Original accounting backend is required')
        await accounting.cancel_pending(lease)
        return
    from hypermesh_service.accounting import for_lease
    accounting=for_lease(store,lease)
    if accounting is not None:
        return await accounting.finish(lease,stopped_at=lease.failed_at or lease.close_requested_at or datetime.now(UTC))
    if payment is None or lease.billing_record_id is None:
        return
    device = (
        store.devices_for(lease.tenant_id).get(lease.device_id)
        if lease.device_id is not None
        else None
    )
    if lease.failed_at is None and not window_not_green(device):
        return
    failed_at = lease.failed_at
    if failed_at is not None and lease.contract_until is not None and lease.activated_at is not None:
        failed_at = min(failed_at, lease.contract_until)
    plan = failure_amounts(lease, failed_at)
    await payment.uncharge_undelivered(
        tenant_id=lease.tenant_id,
        billing_record_id=lease.billing_record_id,
        failed_at=failed_at,
        failure_settlement=plan,
    )
    return {"failure_settlement": plan}


def _lease_start_ready(store: HypermeshStore, lease: Lease) -> bool:
    """Payment may enqueue lease_start. A cold host that can fit is enough.

    A loaded green instance is not required. The host pulls, then loads.
    Window completion still uses ``still_green_for_lease``.
    """

    if lease.protection_requirements:
        return False  # Live verifier is required before a protected payment/start.
    if lease.device_id is None:
        return False
    device = store.devices_for(lease.tenant_id).get(lease.device_id)
    if device is None or (device.private_host and not lease.self_use) or device.selling_held or device.reboot_required or host_update_overdue(store, device):
        return False
    from hypermesh_service.recertification import certification_current
    if not certification_current(device):
        return False
    if lease.kind is LeaseKind.P1_HARDWARE:
        return _device_matches_p1(device, lease.class_id or "")
    catalog_id = (lease.catalog_id or "").strip()
    if not catalog_id:
        return False
    if _device_matches_p2(device, catalog_id):
        return True
    return _cold_catalog_match(store, device, catalog_id)


def lease_payable_before_start(store: HypermeshStore, lease: Lease) -> bool:
    """Whether payment.succeeded for this lease would enqueue lease_start now.

    Mirrors the checks in ``apply_payment_succeeded`` so payment provider can
    refuse a payment that would only be marked refunded on arrival.
    """

    if lease.status is not LeaseStatus.OFFERED:
        return False
    device = (
        store.devices_for(lease.tenant_id).get(lease.device_id)
        if lease.device_id is not None
        else None
    )
    if device is not None and placement_blocked(device):
        return False
    if _other_live_lease_on_device(store, lease):
        # One renter per host: another lease already paid for this device.
        return False
    if not _lease_start_ready(store, lease):
        return False
    # apply_payment_succeeded leaves these leases paid without starting them.
    if device is not None and device_is_heartbeat_stale(store, device):
        return False
    if device is not None and not offers_model_lease(getattr(device, "host_type", None)):
        return False
    return True


def _other_live_lease_on_device(store: HypermeshStore, lease: Lease) -> bool:
    """True when a different paid, starting or active lease holds the device."""

    if lease.device_id is None:
        return False
    live = store.active_lease_on_device(lease.tenant_id, lease.device_id)
    if live is None:
        return False
    if live.id != lease.id:
        return True
    # The lookup returned this lease (already paid); look for any other.
    held = {LeaseStatus.PAID, LeaseStatus.STARTING, LeaseStatus.ACTIVE}
    return any(
        other.id != lease.id and other.device_id == lease.device_id and other.status in held
        for other in store.leases_for(lease.tenant_id).values()
    )


def still_green_for_lease(store: HypermeshStore, lease: Lease) -> bool:
    if lease.device_id is None:
        return False
    device = store.devices_for(lease.tenant_id).get(lease.device_id)
    if device is None:
        return False
    if lease.kind is LeaseKind.P1_HARDWARE:
        return _device_matches_p1(device, lease.class_id)
    if lease.catalog_id is None:
        return False
    return _device_matches_p2(device, lease.catalog_id)




def _drop_expired_provisional_claims(store: HypermeshStore, tenant_id: uuid.UUID, device_id: uuid.UUID) -> None:
    cutoff = datetime.now(UTC) - timedelta(seconds=PROVISIONAL_CLAIM_SECONDS)
    capacity = getattr(store, "shared_capacity", None)
    for stale in list(store.leases_for(tenant_id).values()):
        if (
            stale.device_id == device_id
            and stale.status is LeaseStatus.OFFERED
            and stale.billing_record_id is None
            and stale.accounting_backend is None
            and stale.created_at < cutoff
        ):
            # Shared reservations can outlive the provisional stage. Keep the
            # owner's terminal row so the capacity reconciler can release it.
            retain = bool(stale.offer_request_sha256) or (capacity is not None and capacity.covers(stale))
            if store._persist.release_provisional_claim(tenant_id, stale.id, stale.created_at, retain_receipt=retain):
                store.leases.setdefault(tenant_id, {}).pop(stale.id, None)


@asynccontextmanager
async def provisional_claim_renewal(store, claim):
    stop = asyncio.Event()
    async def renew():
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), PROVISIONAL_CLAIM_SECONDS / 4)
            except TimeoutError:
                renewed_at = datetime.now(UTC)
                if not await asyncio.to_thread(store._persist.renew_provisional_claim, claim.tenant_id, claim.id, claim.created_at, renewed_at):
                    raise HTTPException(409, "Provisional host claim was lost")
                claim.created_at = renewed_at
    try:
        async with asyncio.TaskGroup() as group:
            group.create_task(renew())
            try:
                yield
            finally:
                stop.set()
    except BaseExceptionGroup as exc:
        # Preserve the route's normal HTTP/client exception contract.
        if len(exc.exceptions) == 1:
            raise exc.exceptions[0] from None
        raise


async def create_offered_lease(
    store: HypermeshStore,
    payment: PaymentClient,
    *,
    tenant_id: uuid.UUID,
    body: LeaseCreate,
    authorization: str | None,
    renter_user_id: uuid.UUID | None = None,
    contract: ContractClient | None = None,
    verified_self_use_org: uuid.UUID | None = None,
    renter_organization_id: uuid.UUID | None = None,
    actor_subject: str | None = None,
) -> Lease:
    from hypermesh_service.private_models.admission_contracts import canonical_hash
    accounting=getattr(store,'accounting',None) if not body.self_use else None
    if body.request_id is None:
        raise HTTPException(422,'Lease offers require request_id')
    if body.self_use and (verified_self_use_org is None or body.device_id is None or body.reserved_hours != 1
            or body.purpose not in (None, TICKET_PURPOSE_RENTER)):
        raise HTTPException(403, "Verified owner organization membership required")
    bound_renter = renter_user_id if renter_user_id is not None else body.renter_user_id
    request_payload = body.model_dump(mode="json") | {"renter_user_id": str(bound_renter)}
    if renter_organization_id is not None:
        request_payload['renter_organization_id']=str(renter_organization_id)
    # Default meters retain the pre-meter offer hash, including when explicitly
    # supplied. Non-default meters remain bound to the idempotent request.
    if not body.self_use:
        request_payload.pop("self_use")
    if body.contract_meters == ["wall_time", "capacity_block"]:
        request_payload.pop("contract_meters")
    if body.buyer_use is None:
        request_payload.pop("buyer_use")
    elif body.self_use or accounting is not None or getattr(payment, "currency", None) != "usd":
        raise HTTPException(422, "Buyer use applies only to paid USD lease quotes")
    request_hash = canonical_hash(request_payload) if body.request_id else None
    lease_id = uuid.uuid5(uuid.NAMESPACE_URL, f"hypermesh-offer:{tenant_id}:{bound_renter}:{body.request_id}") if body.request_id else uuid.uuid4()
    from hypermesh_service.processing_fees import configured_processing_fees
    fee_policy = None if body.self_use or accounting is not None else configured_processing_fees().snapshot()
    recovered_versions = None
    recover_created_at = None
    if body.request_id:
        store.reload_billing_state(tenant_id)
        existing = store.leases_for(tenant_id).get(lease_id)
        if existing is not None:
            if existing.offer_request_sha256 != request_hash:
                raise HTTPException(409, "Offer request id was already used for another request")
            if existing.self_use and existing.host_org_id != verified_self_use_org:
                raise HTTPException(403, "Self-use organization membership changed")
            if existing.creation_intent is not None and existing.creation_intent['state'] != 'confirmed':
                from hypermesh_service.lease_reconciliation import resume_intent
                return await resume_intent(store,existing,payment,contract or resolve_contract_client(),authorization=authorization)
            if existing.self_use and existing.contract_id is not None:
                if existing.host_org_id != verified_self_use_org:
                    raise HTTPException(403, "Self-use organization membership changed")
                return await retry_self_use_start(store, existing) if existing.status is LeaseStatus.PAID else existing
            if existing.accounting_backend is not None:
                if accounting is None or accounting.mode != (existing.accounting_backend or '').removeprefix('org:'):
                    raise HTTPException(503,'Original accounting backend is required')
                if existing.accounting_ref is not None:
                    return await _start_authorized_lease(store,existing,payment) if existing.status is LeaseStatus.PAID else existing
                if existing.status is not LeaseStatus.OFFERED:
                    raise HTTPException(409,'Accounting offer was closed')
                return await _fund_neutral_offer(store,existing,payment)
            if existing.billing_record_id is not None:
                return existing
            cutoff = datetime.now(UTC) - timedelta(seconds=PROVISIONAL_CLAIM_SECONDS)
            if existing.status is not LeaseStatus.FAILED and not (
                    existing.status is LeaseStatus.OFFERED and existing.created_at <= cutoff):
                raise HTTPException(409, "Offer request is still being processed")
            fee_policy = existing.processing_fee_policy
            recovered_versions = (existing.ruleset_version, existing.throughput_map_version)
            recover_created_at = existing.created_at
            # Keep the owner row through validation and placement. Replacement
            # below compares this generation atomically; it never deletes first.
    store.reload_host_eligibility(tenant_id)
    if body.kind is LeaseKind.P1_HARDWARE:
        hw = store.classes_for(tenant_id).get(body.class_id or "")
        if hw is None or not hw.public_sku:
            raise HTTPException(status_code=404, detail="Hardware class not found")
        class_id = hw.id
        catalog_id = None
        amount_cents = 0 if body.self_use or accounting is not None else lease_amount_cents(
            kind=str(body.kind),
            reserved_hours=body.reserved_hours,
            hourly_rate_cents=hw.hourly_rate_cents,
        )
    else:
        entry = store.catalog_for(tenant_id).get(body.catalog_id or "")
        if entry is None:
            raise HTTPException(status_code=404, detail="Catalog id not found")
        if entry.runtime == HALO_VULKAN_PROFILE:
            require_halo_vulkan_scope(entry.class_id, self_use=body.self_use and body.device_id is not None)
        refuse_uncertified_catalog(entry)
        class_id = entry.class_id
        catalog_id = entry.id
        amount_cents = 0 if body.self_use or accounting is not None else lease_amount_cents(
            kind=str(body.kind),
            reserved_hours=body.reserved_hours,
            loaded_hour_min_cents=entry.loaded_hour_min_cents,
        )

    if not body.self_use and set(body.contract_meters) & {'token_digest_count', 'prompt_digest_count'}:
        raise HTTPException(409, 'Digest meters are not available')

    receipt_throughput_version = throughput_version(entry) if catalog_id else None
    placement = {'private_owner_device': body.device_id} if body.self_use else {}
    device = await pick_device_with_grace(store, tenant_id, body, **placement)
    if body.self_use and device.host_org_id != verified_self_use_org:
        raise HTTPException(403, "Self-use requires a host in your verified organization")
    if catalog_id == HALO_VULKAN_CATALOG and device.class_id != HALO_VULKAN_CLASS_ID:
        raise HTTPException(409, "Halo Vulkan catalog requires a Halo device")
    if device.class_id == HALO_VULKAN_CLASS_ID:
        require_halo_capacity(store, tenant_id, device.id)
    if store.active_lease_on_device(tenant_id, device.id) is not None:
        raise HTTPException(status_code=409, detail="Device already has a live lease")

    bound_renter = renter_user_id if renter_user_id is not None else body.renter_user_id
    if bound_renter is None:
        raise HTTPException(status_code=400, detail="renter_user_id required")
    purpose = (
        normalize_ticket_purpose(body.purpose)
        if body.purpose is not None
        else TICKET_PURPOSE_RENTER
    )
    if body.purpose is None and authorization:
        inherited = purpose_from_authorization(authorization)
        if inherited is not None:
            purpose = inherited
    if body.self_use:
        amount_cents = 0
        purpose = TICKET_PURPOSE_RENTER
    if not body.self_use and accounting is None and amount_cents <= 0:
        raise LeasePrecondition(
            422,
            CODE_LEASE_PRICE_MISSING,
            "lease price is not set",
        )
    if not body.self_use and accounting is None:
        if not device.host_org_id:
            raise HTTPException(409, "Paid lease requires a host organization")
        if getattr(payment, "currency", "usdc") != "usd" and not device.usdc_pubkey:
            raise HTTPException(409, "Paid lease requires the host wallet before payment")
    client = contract if contract is not None else resolve_contract_client()
    unset = misconfigured_contract_code(client)
    if unset is not None:
        raise AiuditorCallError(unset)
    metadata = {
        "lease_id": str(lease_id),
        "kind": str(body.kind),
        "class_id": class_id,
    }
    if body.contract_id is not None:
        metadata["contract_id"] = str(body.contract_id)
    if catalog_id:
        metadata["catalog_id"] = catalog_id
    if body.buyer_use is not None:
        metadata["buyer_use"] = body.buyer_use
    # Claim the host before any remote record exists. The claim is a provisional
    # lease row written under the device lock the validation scheduler takes: a
    # validation that reserved the host first refuses it here, and one that
    # follows sees the claim and is refused. It expires, so a crash cannot leak it.
    _drop_expired_provisional_claims(store, tenant_id, device.id)
    from hypermesh_service.lease_checkout import checkout_window
    claim = Lease(
        self_use=body.self_use,
        creation_intent={'state':'pending','checkout_expires_at': (datetime.now(UTC) + checkout_window()).isoformat(),'actor_sub':actor_subject or str(bound_renter),'amount_cents':amount_cents,'metadata':metadata,
                         'contract_id':str(body.contract_id) if body.contract_id else None,'meters':body.contract_meters},
        accounting_backend=(("org:" if renter_organization_id is not None else "") + accounting.mode) if accounting else None,
        accounting_quantity={'amount':body.reserved_hours*3600000,'unit':'milliseconds'} if accounting else None,
        id=lease_id,
        offer_request_sha256=request_hash,
        processing_fee_policy=fee_policy,
        tenant_id=tenant_id,
        kind=body.kind,
        status=LeaseStatus.OFFERED,
        renter_user_id=bound_renter,
        renter_organization_id=renter_organization_id,
        class_id=class_id,
        catalog_id=catalog_id,
        device_id=device.id,
        host_org_id=device.host_org_id,
        reserved_hours=body.reserved_hours,
        protection_requirements=body.protection_requirements,
        protection_policy_version=body.protection_policy_version,
        created_at=datetime.now(UTC),
        ruleset_version=recovered_versions[0] if recovered_versions is not None else ("organization-self-use/v1" if body.self_use else LEASE_RULESET_VERSION),
        throughput_map_version=recovered_versions[1] if recovered_versions is not None else receipt_throughput_version,
        purpose=purpose,
    )
    cutoff = datetime.now(UTC) - timedelta(seconds=PROVISIONAL_CLAIM_SECONDS)
    held = sum(
        1
        for other in store.leases_for(tenant_id).values()
        if other.renter_user_id == bound_renter
        and other.status is LeaseStatus.OFFERED
        and other.billing_record_id is None
        and other.created_at > cutoff
    )
    if held >= PROVISIONAL_CLAIMS_PER_RENTER:
        raise HTTPException(status_code=429, detail="Too many checkouts in progress")
    if not store.add_lease_unless_lab_reserved(claim, recover_created_at=recover_created_at):
        raise HTTPException(status_code=409, detail="Device is reserved or has a checkout in progress, or too many checkouts are open")
    from hypermesh_service.lease_reconciliation import resume_intent
    return await resume_intent(store,claim,payment,client,authorization=authorization)


async def _fund_neutral_offer(store, lease, payment):
    accounting=getattr(store,'accounting',None)
    if accounting is None or accounting.mode!=(lease.accounting_backend or '').removeprefix('org:'):
        raise HTTPException(503,'Original accounting backend is required')
    # Reuse the existing cross-replica owner claim with a domain-separated key.
    key=uuid.uuid5(lease.id,'neutral-accounting-admission')
    async with store.payment_callback_lock(lease.tenant_id, key, lease.id) as acquired:
        if not acquired:raise HTTPException(409,'Accounting offer is being reconciled')
        store.reload_billing_state(lease.tenant_id)
        lease=store.leases_for(lease.tenant_id).get(lease.id) or lease
        if lease.accounting_ref:
            return await _start_authorized_lease(store,lease,payment) if lease.status is LeaseStatus.PAID else lease
        if lease.status is not LeaseStatus.OFFERED:
            raise HTTPException(409,'Accounting offer was closed')
        try:
            binding=await accounting.reserve(lease)
        except HTTPException as exc:
            if exc.status_code in (400,401,403,404,410,422,501):
                # A definitive denial must not retain a provisional host claim.
                # Cancellation releases the host first and keeps retryable quota
                # cleanup state if its own accounting request is unavailable.
                try:
                    await cancel_renter_lease(store,lease.tenant_id,lease.id,payment=payment)
                except HTTPException:
                    logger.warning('Accounting denial cleanup remains pending for lease %s',lease.id)
            raise
        funded=lease.model_copy(update=binding|{'status':LeaseStatus.PAID})
        if not store.add_lease_unless_lab_reserved(funded,expected_created_at=lease.created_at):
            # The allocation succeeded but the owner claim lost. Compensate the
            # same reservation, never repeat the purchase or start work.
            await accounting.finish(funded,stopped_at=lease.created_at)
            raise HTTPException(409,'Lease placement changed during accounting')
        record_lease_audit(store,funded)
        return await _start_authorized_lease(store,funded,payment)


async def _refund_unstarted_lease(store, paid, payment, reason):
    from hypermesh_service.accounting import for_lease
    from hypermesh_service.lease_reconciliation import request_refund
    accounting=for_lease(store,paid)
    if accounting is not None:await accounting.finish(paid,stopped_at=paid.created_at)
    return await request_refund(store,paid,payment,reason)


async def apply_payment_succeeded(store, payload, payment=None):
    async with store.payment_callback_lock(payload.tenant_id, payload.billing_record_id) as acquired:
        if not acquired:
            store.reload_host_eligibility(payload.tenant_id, tables=("leases",))
            lease = store.lease_by_billing_record(payload.billing_record_id)
            return lease if lease is not None and lease.tenant_id == payload.tenant_id else None
        return await _apply_owned_payment_succeeded(store, payload, payment)


async def _apply_owned_payment_succeeded(store, payload, payment):
    from hypermesh_service.lease_reconciliation import reconcile_payment
    store.reload_billing_state(payload.tenant_id)
    lease = store.lease_by_billing_record(payload.billing_record_id)
    if lease is None or lease.tenant_id != payload.tenant_id:
        return None
    async with store.payment_callback_lock(lease.tenant_id, lease.id) as acquired:
        if not acquired:
            return store.leases_for(lease.tenant_id).get(lease.id)
        store.reload_billing_state(lease.tenant_id)
        lease = store.leases_for(lease.tenant_id).get(lease.id) or lease
        return await reconcile_payment(store, lease, payment)


async def retry_self_use_start(store: HypermeshStore, lease: Lease, *, now: datetime | None = None) -> Lease:
    """Recover a committed reservation after a crash or a failed start operation."""
    key = f"self-use-start:{lease.id}"
    if not store.try_tenant_job_lock(lease.tenant_id, key):
        return lease
    try:
        store.reload_host_eligibility(lease.tenant_id)
        current = store.leases_for(lease.tenant_id).get(lease.id) or lease
        if not current.self_use or current.status not in {LeaseStatus.PAID, LeaseStatus.STARTING}:
            return current
        clock = now or datetime.now(UTC)
        deadline = current.created_at + timedelta(hours=1)
        if current.contract_until is not None:
            deadline = min(deadline, current.contract_until)
        if current.contract_until is None or clock >= deadline:
            return await fail_lease(store, current.tenant_id, current.id,
                reason="self_use_start_expired", failed_at=clock)
        if current.status is LeaseStatus.STARTING:
            # Start insertion itself can fail after the status CAS. Reusing the
            # pinned job is idempotent and never replaces a dispatched start.
            if store.lease_start_job(current.tenant_id, current.id) is None:
                _enqueue_lease_start(store, current)
            return current
        return await _start_authorized_lease(store, current, None)
    finally:
        store.release_tenant_job_lock(lease.tenant_id, key)


async def _start_authorized_lease(store: HypermeshStore, paid: Lease, payment: PaymentClient | None) -> Lease:
    """Normal placement/start checks shared by settled and authorized self-use leases."""
    lease = paid
    if paid.status is not LeaseStatus.PAID:
        return paid
    from hypermesh_service.shared_capacity import require_shared_reservation
    await require_shared_reservation(store, paid)
    from hypermesh_service.accounting import for_lease
    accounting=for_lease(store,paid)
    if accounting is not None:await accounting.authorize(paid)
    held_device = (
        store.devices_for(paid.tenant_id).get(paid.device_id)
        if paid.device_id is not None
        else None
    )
    if held_device is not None and held_device.reboot_required:
        return await _refund_unstarted_lease(store, paid, payment, 'reboot_required')
    if held_device is not None and placement_blocked(held_device):
        return await _refund_unstarted_lease(store, paid, payment, "owner_closure_draining")

    # Reload persisted leases after this lease's claim so a sibling paid on
    # another replica is seen. Claim-then-check means two leases on one host
    # can never both start (at worst both are refunded); the atomic per-host
    # claim is a follow-up.
    store.reload_host_eligibility(paid.tenant_id, tables=("leases",))
    private_closed = False
    if paid.private_model is not None:
        # An owner may close the revision while the offer awaited payment.
        from hypermesh_service.private_models.renter import authorize_lease
        try:
            await authorize_lease(paid.tenant_id, paid.id, require_download=False)
        except HTTPException as exc:
            if exc.status_code >= 500:
                raise
            private_closed = True
    lab_reserved = paid.device_id is not None and paid.device_id in store.reserved_lab_devices(paid.tenant_id)
    if (
        private_closed
        or lab_reserved
        or not _lease_start_ready(store, paid)
        or _other_live_lease_on_device(store, paid)
    ):
        failure = (
            "private_model_closed" if private_closed
            else "lab_reserved" if lab_reserved
            else "not_green"
        )
        return await _refund_unstarted_lease(store, paid, payment, failure)

    stale_device = (
        store.devices_for(paid.tenant_id).get(paid.device_id)
        if paid.device_id is not None
        else None
    )
    if stale_device is not None and device_is_heartbeat_stale(store, stale_device):
        # Stay paid. Do not start, stop, end, or refund because the heartbeat is stale.
        return paid
    if stale_device is not None and not offers_model_lease(
        getattr(stale_device, "host_type", None)
    ):
        # Supervisor, or a missing host_type, does not start a model lease.
        return paid

    # Allocation can fail on contention, exhausted addresses or conflicting
    # gateway keys. Leave PAID retryable until the peer has been persisted.
    start_intent = paid.creation_intent
    if paid.device_id is not None:
        allocated = allocate_tunnel(
            store,
            tenant_id=paid.tenant_id,
            lease_id=paid.id,
            device_id=paid.device_id,
            reserved_hours=paid.reserved_hours,
        )
        from hypermesh_service.meter_gateway import bound_intent
        start_intent = bound_intent(paid, allocated.assigned_gateway_id)
    starting = paid.model_copy(update={"status": LeaseStatus.STARTING})
    if paid.private_model is not None:
        # Closure revokes the lease under a row lock; claim paid -> starting
        # under that same lock so the two cannot both win.
        if not store.claim_lease_transition(
            paid.tenant_id, paid.id, expect_status=LeaseStatus.PAID,
            status=LeaseStatus.STARTING, private_open=True,
        ):
            current = store.leases_for(paid.tenant_id).get(paid.id)
            if current is not None and current.status is not LeaseStatus.PAID:
                return current
            # Still paid but the claim lost: the revision closed. Nothing starts.
            return await _refund_unstarted_lease(store, paid, payment, "private_model_closed")
    elif paid.self_use or paid.accounting_ref is not None:
        if not store.claim_lease_transition(paid.tenant_id, paid.id,
                expect_status=LeaseStatus.PAID, status=LeaseStatus.STARTING, lab_free=True):
            return store.leases_for(paid.tenant_id).get(paid.id) or paid
        starting = store.leases_for(paid.tenant_id)[paid.id]
    else:
        from hypermesh_service.lease_transactions import commit_decision
        starting=commit_decision(store,paid,expected={'status':LeaseStatus.PAID,'failed_at':None,
            'creation_intent':paid.creation_intent},
            updates={'status':LeaseStatus.STARTING,'creation_intent':start_intent},
            operation='owner-starting',host_free=True)
        if starting is None:return store.leases_for(paid.tenant_id).get(paid.id) or paid
    if paid.private_model is not None or paid.self_use or paid.accounting_ref is not None:
        record_lease_audit(store, starting)
    if starting.device_id is None:
        return starting
    await _reload_private_pending_starts(store, starting)
    _enqueue_lease_start(store, starting)
    return starting




async def complete_green_window(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    lease_id: uuid.UUID,
    payment: PaymentClient | None = None,
) -> Lease:
    lease = store.leases_for(tenant_id).get(lease_id)
    if lease is None:
        raise HTTPException(status_code=404, detail="Lease not found")
    if lease.status in {LeaseStatus.SUSPENDED, LeaseStatus.ENDED} and lease.close_requested_at is not None:
        return await _complete_lease_window(store, lease, payment=payment)
    if lease.status is not LeaseStatus.ACTIVE:
        raise HTTPException(status_code=409, detail="Only an active lease can complete a green window")
    if lease.failed_at is not None:
        # A recorded failure is unsettled while the lease is still active.
        # Do not write a full payout if the box has gone green again.
        return await fail_lease(
            store,
            tenant_id,
            lease_id,
            reason="recorded host failure",
            payment=payment,
        )
    if not still_green_for_lease(store, lease):
        return await fail_lease(
            store, tenant_id, lease_id, reason="cert failed before window end", payment=payment
        )
    if lease.activated_at is not None:
        window_end = lease.activated_at + timedelta(hours=lease.reserved_hours)
        if lease.contract_until is not None:
            window_end = min(window_end, lease.contract_until)
        if datetime.now(UTC) < window_end:
            raise HTTPException(409, "Lease window has not ended; early closure requires an operator")
    return await _complete_lease_window(store, lease, payment=payment)


async def _complete_lease_window(store, lease, *, payment, stop_completed=False):
    """Freeze delivered time before owner I/O, including historical ended rows."""
    if lease.ended_at is not None and lease.close_requested_at is not None:
        return lease
    from hypermesh_service.meter_forwarding import enabled_lease
    if enabled_lease(lease):
        revoke_tunnels_for_lease(store, lease.tenant_id, lease.id)
        revoke_lease_ticket(store, lease.tenant_id, lease.id)
    if lease.billing_record_id is not None and payment is None:
        raise HTTPException(503, "Payment owner required to settle completed window")
    if _renter_close_unsettled(lease):
        return await _settle_renter_close(
            store, lease.tenant_id, lease, payment=payment,
            closed_at=lease.close_requested_at, stop_completed=stop_completed,
        )
    from hypermesh_service.meter_gateway import drain
    await drain(store, lease)
    historical = lease.status is LeaseStatus.ENDED and lease.ended_at is not None
    closed_at = lease.ended_at if historical else datetime.now(UTC)
    if not store.claim_lease_transition(
        lease.tenant_id, lease.id, expect_status=lease.status,
        status=None if historical else LeaseStatus.SUSPENDED,
        close_requested_at=closed_at, reconcile_ended=historical,
    ):
        current = store.leases_for(lease.tenant_id).get(lease.id) or lease
        if _renter_close_unsettled(current):
            return await _settle_renter_close(
                store, current.tenant_id, current, payment=payment,
                closed_at=current.close_requested_at, stop_completed=stop_completed,
            )
        return current
    claimed = store.leases_for(lease.tenant_id).get(lease.id) or lease
    return await _settle_renter_close(
        store, claimed.tenant_id, claimed, payment=payment,
        closed_at=claimed.close_requested_at, stop_completed=stop_completed,
    )


async def fail_lease(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    lease_id: uuid.UUID,
    *,
    reason: str,
    payment: PaymentClient | None = None,
    failed_at: datetime | None = None,
    stop_before_settlement: bool = False,
    stop_completed: bool = False,
) -> Lease:
    lease = store.leases_for(tenant_id).get(lease_id)
    if lease is None:
        raise HTTPException(status_code=404, detail="Lease not found")
    if lease.status is LeaseStatus.SUSPENDED and lease.close_requested_at is not None:
        return lease
    if lease.status in {LeaseStatus.ENDED, LeaseStatus.FAILED, LeaseStatus.REFUNDED}:
        return lease
    from hypermesh_service.meter_forwarding import enabled_lease
    if enabled_lease(lease):
        # Direct failure callers also revoke before any unavailable metering.
        revoke_tunnels_for_lease(store, tenant_id, lease.id)
        revoke_lease_ticket(store, tenant_id, lease.id)
        if not stop_completed:
            _enqueue_lease_stop(store, lease)
        from hypermesh_service.meter_gateway import drain
        await drain(store, lease)
        stop_before_settlement=True
    if lease.failed_at is None:
        stamped = failed_at or datetime.now(UTC)
        if stamped.tzinfo is None:
            stamped = stamped.replace(tzinfo=UTC)
        # Record the failure time with the same conditional update the
        # offline sweep uses, then settle from the stored row. A replica
        # with a stale copy must not overwrite a failure time another caller
        # already recorded (payment provider settles from the stored time).
        current = lease
        for _ in range(3):
            won = store.claim_lease_transition(
                tenant_id, current.id, expect_status=current.status, failed_at=stamped
            )
            current = store.leases_for(tenant_id).get(lease_id)
            if current is None:
                raise HTTPException(status_code=404, detail="Lease not found")
            if won:
                break
            if current.failed_at is not None or current.status in {
                LeaseStatus.ENDED,
                LeaseStatus.FAILED,
                LeaseStatus.REFUNDED,
            }:
                # Another caller recorded the failure (it settles it, or a
                # later offline sweep finishes it), or the lease has ended.
                return current
            # Only the status was stale (for example starting -> active).
        else:
            logger.warning("lease %s failure claim kept losing; not failed", lease_id)
            return current
        lease = current
    if stop_before_settlement:
        revoke_tunnels_for_lease(store, tenant_id, lease.id)
        revoke_lease_ticket(store, tenant_id, lease.id)
        if not stop_completed:
            _enqueue_lease_stop(store, lease)
    reconciliation = await uncharge_undelivered_remainder(store, lease, payment)
    if not stop_before_settlement:
        revoke_tunnels_for_lease(store, tenant_id, lease.id)
        revoke_lease_ticket(store, tenant_id, lease.id)
        if not stop_completed:
            _enqueue_lease_stop(store, lease)
    failed = lease.model_copy(
        update={"status": LeaseStatus.FAILED, "ended_at": datetime.now(UTC),
                "accounting_reconciliation": reconciliation}
    )
    write_transition(store, "leases", failed, reason=reason)
    if enabled_lease(failed):
        revoke_tunnels_for_lease(store, tenant_id, failed.id)
    record_lease_audit(store, failed, reason=reason)
    record_lease("failed", reason)
    payload = failed.to_event_payload()
    payload["reason"] = reason
    await _publish_lease_boundary(
        store,
        tenant_id=tenant_id,
        event_type=LEASE_FAILED_V1,
        payload=payload,
    )
    return failed


async def cancel_renter_lease(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    lease_id: uuid.UUID,
    *,
    payment: PaymentClient | None = None,
    offered_only: bool = False,
    reason: str = "renter_cancelled",
    stop_completed: bool = False,
) -> Lease:
    """Renter stop. Uncharge unused time. Do not count it as a fleet failure.

    Delivered minutes stay charged and are owed to the host. Unused time is
    uncharged, including when the window is still green. Nothing delivered
    (the same minute as activation) refunds the row and writes no payout.
    ``hypermesh.lease.failed.v1`` is not published. A lease that is already
    ended, failed, or refunded is returned unchanged.

    The close is claimed (status ``refunded``, no ``ended_at``) together with
    its time, in one conditional update, before the settlement call. If that
    call fails, the claim stays, and a repeat close retries the same
    settlement for the same close time.
    """

    lease = store.leases_for(tenant_id).get(lease_id)
    if lease is None:
        raise HTTPException(status_code=404, detail="Lease not found")
    if lease.accounting_backend is not None and lease.accounting_ref is None:
        accounting=getattr(store,'accounting',None)
        if accounting is None:raise HTTPException(503,'Original accounting backend is required')
        if lease.status is LeaseStatus.OFFERED:
            if not store.claim_lease_transition(tenant_id,lease_id,expect_status=LeaseStatus.OFFERED,
                    status=LeaseStatus.REFUNDED,close_requested_at=datetime.now(UTC)):
                raise HTTPException(409,'Accounting offer changed during cancellation')
            lease=store.leases_for(tenant_id)[lease_id]
        elif not _renter_close_unsettled(lease):
            return lease
        await accounting.cancel_pending(lease)
        store.claim_lease_transition(tenant_id,lease_id,expect_status=LeaseStatus.REFUNDED,
            ended_at=lease.close_requested_at,gross_cents=None)
        return store.leases_for(tenant_id)[lease_id]
    if offered_only:
        # Claim against persisted state before any refund, revocation or job.
        # A sibling payment transition must compete for the same OFFERED row.
        if not store.claim_lease_transition(
            tenant_id, lease_id, expect_status=LeaseStatus.OFFERED,
            status=LeaseStatus.REFUNDED,
        ):
            raise HTTPException(status_code=403, detail="Paid reservations cannot be ended early by the renter")
        withdrawn = store.leases_for(tenant_id)[lease_id].model_copy(
            update={"ended_at": datetime.now(UTC)}
        )
        store.leases_for(tenant_id)[lease_id] = withdrawn
        record_lease_audit(store, withdrawn, reason="renter_cancelled")
        return withdrawn
    if _renter_close_unsettled(lease):
        return await _settle_renter_close(
            store,
            tenant_id,
            lease,
            payment=payment,
            closed_at=lease.close_requested_at or datetime.now(UTC),
            reason=reason,
            stop_completed=stop_completed,
        )
    if (lease.status is LeaseStatus.ENDED and lease.ended_at is not None
        and lease.close_requested_at is None and lease.failed_at is None
        and delivered_gross_cents(lease, now=lease.ended_at) < (lease.gross_cents or 0)):
        return await _complete_lease_window(store, lease, payment=payment, stop_completed=True)
    if lease.status in {LeaseStatus.ENDED, LeaseStatus.FAILED, LeaseStatus.REFUNDED}:
        return lease
    if lease.failed_at is not None:
        # Renter close must not prorate over an unsettled host failure.
        return await fail_lease(
            store,
            tenant_id,
            lease_id,
            reason="recorded host failure",
            payment=payment,
        )
    # Claim the close before settling. A host failure recorded on another
    # replica owns the lease, and its settlement must not be the renter's.
    # The close time is written with the claim. It fixes the delivered
    # amount, so a retry on any replica sends the same settlement.
    from hypermesh_service.meter_gateway import drain
    await drain(store, lease)
    prior = lease.status
    closed_at = datetime.now(UTC)
    if not store.claim_lease_transition(
        tenant_id,
        lease.id,
        expect_status=prior,
        status=LeaseStatus.REFUNDED,
        close_requested_at=closed_at,
    ):
        current = store.leases_for(tenant_id).get(lease_id) or lease
        if _renter_close_unsettled(current):
            # This replica's row was stale. Another close holds the claim
            # but has not finished, so finish it with its stored close time.
            return await _settle_renter_close(
                store,
                tenant_id,
                current,
                payment=payment,
                closed_at=current.close_requested_at or closed_at,
                reason=reason,
                stop_completed=stop_completed,
            )
        return current
    claimed = store.leases_for(tenant_id).get(lease_id) or lease
    return await _settle_renter_close(
        store,
        tenant_id,
        claimed,
        payment=payment,
        closed_at=closed_at,
        reason=reason,
        stop_completed=stop_completed,
    )


def _renter_close_unsettled(lease: Lease) -> bool:
    """A claimed refund or completed window whose settlement is not confirmed yet.

    Every finished close records ``ended_at``. Only a settling close leaves it
    empty, and only that claim records ``close_requested_at`` (an unpaid offer
    withdrawal does not settle anything).
    """

    return (
        lease.status in {LeaseStatus.REFUNDED, LeaseStatus.SUSPENDED}
        and lease.ended_at is None
        and lease.close_requested_at is not None
    )


async def _settle_renter_close(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    lease: Lease,
    *,
    payment: PaymentClient | None,
    closed_at: datetime,
    reason: str = "renter_cancelled",
    stop_completed: bool = False,
) -> Lease:
    """Settle a claimed close, then record the result and owe the host.

    Access is revoked and the stop queued before payment provider is called.
    While financial settlement is pending, a completed-window claim holds host
    capacity until the stop passes. A failed settle call keeps the claim; a
    repeat close retries the same settlement
    with the stored close time, and payment provider keeps the first one.
    """

    if lease.status is LeaseStatus.SUSPENDED and lease.billing_record_id is not None and payment is None:
        raise HTTPException(503, "Payment owner required to settle completed window")
    # The original ended audit is durable repair context across replicas and
    # failed owner calls. A historical financial correction must not repeat
    # that already-recorded customer lifecycle completion.
    prior_completion = (
        lease.status is LeaseStatus.SUSPENDED
        and store.has_lease_completion(tenant_id, lease.id)
    )
    revoke_tunnels_for_lease(store, tenant_id, lease.id)
    revoke_lease_ticket(store, tenant_id, lease.id)
    if not stop_completed:
        _enqueue_lease_stop(store, lease)
    from hypermesh_service.accounting import for_lease
    accounting=for_lease(store,lease)
    from hypermesh_service.meter_forwarding import enabled_lease, finish
    metered = enabled_lease(lease)
    reconciliation = (await finish(store,lease) if metered else
        await accounting.finish(lease,stopped_at=closed_at) if accounting is not None else None)
    delivered = 0 if lease.self_use or accounting is not None else delivered_gross_cents(lease, now=closed_at)
    reserved = lease.gross_cents if lease.gross_cents is not None else 0
    if not metered and payment is not None and lease.billing_record_id is not None:
        await payment.uncharge_undelivered(
            tenant_id=lease.tenant_id,
            billing_record_id=lease.billing_record_id,
            delivered_cents=delivered,
            reserved_cents=reserved,
        )
    charged = lease.gross_cents if metered else delivered if lease.gross_cents is not None else None
    terminal_status = LeaseStatus.ENDED if lease.status is LeaseStatus.SUSPENDED else LeaseStatus.REFUNDED
    if terminal_status is LeaseStatus.ENDED:
        reason = "contract_window_complete"
    refunded = lease.model_copy(
        update={
            "status": terminal_status,
            "ended_at": closed_at,
            "gross_cents": charged,
        }
    )
    # One conditional update sets ended_at and the charged amount together.
    # Concurrent retries may all reach here; only the winner writes the
    # audit row and publishes the payout event.
    event_scope = (transition("leases", lease.id)
                   if terminal_status is LeaseStatus.ENDED and not prior_completion
                   else nullcontext())
    with event_scope:
        won = store.claim_lease_transition(
            tenant_id,
            lease.id,
            expect_status=lease.status,
            status=LeaseStatus.ENDED if terminal_status is LeaseStatus.ENDED else None,
            ended_at=closed_at,
            gross_cents=charged,
            accounting_reconciliation=reconciliation,
        )
    if not won:
        current = store.leases_for(tenant_id).get(lease.id) or lease
        if (current.status in {LeaseStatus.ENDED, LeaseStatus.FAILED, LeaseStatus.REFUNDED}
                and current.gross_cents != charged):
            raise HTTPException(409, "Owner terminal charge changed during settlement")
        return current
    refunded = store.leases_for(tenant_id).get(lease.id) or refunded
    if metered:
        revoke_tunnels_for_lease(store, tenant_id, lease.id)
    if not prior_completion:
        record_lease_audit(store, refunded, reason=reason)
    if terminal_status is LeaseStatus.ENDED and not prior_completion:
        record_lease("ended")
        await _publish_lease_boundary(
            store, tenant_id=tenant_id, event_type=LEASE_ENDED_V1,
            payload=refunded.to_event_payload(),
        )
    return refunded


async def apply_lease_violation(store, tenant_id, lease_id, *, action, reason=None,
                                payment=None, operation_id=None):
    from hypermesh_service.violation_operations import violation_operation
    # Legacy callers get deterministic replay identity too, never a fresh refund.
    operation_id = operation_id or uuid.uuid5(lease_id, f"{tenant_id}:{action}:{reason}")
    with violation_operation(store._persist, tenant_id, lease_id, operation_id, action, reason) as receipt:
        store.reload_host_eligibility(tenant_id, tables=("leases",))
        if not receipt['completed']:
            result = await _apply_lease_violation(store, tenant_id, lease_id,
                action=action, reason=reason, payment=payment)
            if action in {"stop", "refund"} and (
                result.status not in {LeaseStatus.ENDED, LeaseStatus.FAILED, LeaseStatus.REFUNDED}
                or _renter_close_unsettled(result)
            ):
                raise HTTPException(503, "Lease enforcement is pending; retry")
            receipt['complete']()
            return result
        current = store.leases_for(tenant_id).get(lease_id)
        if current is None:
            raise HTTPException(404, 'Lease not found')
        return current


async def _apply_lease_violation(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    lease_id: uuid.UUID,
    *,
    action: str,
    reason: str | None = None,
    payment: PaymentClient | None = None,
) -> Lease:
    """Suspend new work, stop the lease, or refund unused. Ticket is revoked."""

    lease = store.leases_for(tenant_id).get(lease_id)
    if lease is None:
        raise HTTPException(status_code=404, detail="Lease not found")
    if lease.status is LeaseStatus.SUSPENDED and (action == "suspend" or lease.close_requested_at is not None):
        return lease
    if lease.status in {LeaseStatus.ENDED, LeaseStatus.FAILED, LeaseStatus.REFUNDED}:
        return lease
    note = (reason or action).strip() or action
    if action == "suspend":
        revoke_tunnels_for_lease(store, tenant_id, lease.id)
        revoke_lease_ticket(store, tenant_id, lease.id)
        parked = lease.model_copy(update={"status": LeaseStatus.SUSPENDED})
        store.leases_for(tenant_id)[lease.id] = parked
        record_lease_audit(store, parked, reason=note)
        return parked
    from hypermesh_service.meter_forwarding import enabled_lease
    if action == 'refund' and enabled_lease(lease):
        raise HTTPException(409,'Token meter failure refunds are not supported')
    if action == "refund" and payment is not None and lease.billing_record_id is not None:
        await payment.uncharge_undelivered(
            tenant_id=lease.tenant_id,
            billing_record_id=lease.billing_record_id,
        )
        revoke_tunnels_for_lease(store, tenant_id, lease.id)
        revoke_lease_ticket(store, tenant_id, lease.id)
        _enqueue_lease_stop(store, lease)
        refunded = lease.model_copy(
            update={"status": LeaseStatus.REFUNDED, "ended_at": datetime.now(UTC)}
        )
        write_transition(store, "leases", refunded, reason=note)
        record_lease_audit(store, refunded, reason=note)
        payload = refunded.to_event_payload()
        payload["reason"] = note
        await _publish_lease_boundary(
            store,
            tenant_id=tenant_id,
            event_type=LEASE_FAILED_V1,
            payload=payload,
        )
        return refunded
    # Security stop must revoke access even if count draining is unavailable.
    revoke_tunnels_for_lease(store, tenant_id, lease.id)
    revoke_lease_ticket(store, tenant_id, lease.id)
    _enqueue_lease_stop(store, lease)
    return await fail_lease(store, tenant_id, lease_id, reason=note, payment=payment)


def _start_matches_private_pin(job: CertJob, lease: Lease) -> bool:
    if lease.private_model is None:
        return True
    pin = lease.private_model
    target = pin["target"]
    return (
        job.device_id == lease.device_id
        and job.catalog_id == f"private-{uuid.UUID(pin['validation_id']).hex}"
        and job.source_ref == f"hmblob:{target['revision_id']}"
        and job.file_hash == f"sha256:{target['file_sha256']}"
        and job.size_bytes == target["size_bytes"]
        and job.image_ref == target["runtime_image"]
        and job.runtime == target["runtime"]
    )


def _enqueue_lease_start(store: HypermeshStore, lease: Lease) -> CertJob:
    """Payment first-start or operator remint. Caller must pass a real lease row.

    Reuses a pending job for this lease. A completed start does not block remint.
    Pins catalog_id / image_ref / runtime from the catalog. Empty digest stays
    empty — Host refuses. No digest is synthesized. Not a second payment path.

    A stale heartbeat refuses a new start. An existing pending start is left
    in place. The lease row is not stopped, ended, or refunded.

    A supervisor, or a missing host_type, refuses lease_start. A pending
    start is not handed back to that host.
    """

    refuse_unverified_protected_lease(lease)
    device = (
        store.devices_for(lease.tenant_id).get(lease.device_id)
        if lease.device_id is not None
        else None
    )
    if device is not None and device.reboot_required:
        raise HTTPException(status_code=409, detail="reboot_required")
    if device is not None and not offers_model_lease(getattr(device, "host_type", None)):
        raise HTTPException(status_code=409, detail=LEASE_START_NOT_MODEL)
    pending = [
        job
        for job in store.jobs_for(lease.tenant_id).values()
        if job.kind is JobKind.LEASE_START
        and job.lease_id == lease.id
        and job.status is JobStatus.PENDING
        and _start_matches_private_pin(job, lease)
    ]
    if pending:
        return store.add_pending_start_once(pending[0])
    if device is not None and host_update_overdue(store, device):
        raise HTTPException(status_code=409, detail="host_update_overdue")
    if device is not None and device_is_heartbeat_stale(store, device):
        raise HTTPException(status_code=409, detail=LEASE_START_STALE)
    catalog = store.catalog_for(lease.tenant_id).get(lease.catalog_id or "")
    from hypermesh_service.catalog_pack import runtime_reference
    # Host refuses an empty runtime. The model content hash is a separate field.
    digest = runtime_reference(catalog.image_ref) if catalog else ""
    runtime = LEASE_START_RUNTIME
    if catalog is not None and catalog.runtime == HALO_VULKAN_PROFILE:
        require_halo_vulkan_scope(device.class_id if device else None, self_use=lease.self_use)
        if (catalog.class_id != device.class_id or lease.class_id != device.class_id
                or lease.private_model is not None):
            raise HTTPException(409, "Halo Vulkan lease and catalog class must match the device")
        require_halo_capacity(store, lease.tenant_id, device.id)
        runtime = HALO_VULKAN_PROFILE
    job = CertJob(
        id=uuid.uuid4(),
        tenant_id=lease.tenant_id,
        device_id=lease.device_id or uuid.UUID(int=0),
        kind=JobKind.LEASE_START,
        lease_id=lease.id,
        catalog_id=lease.catalog_id,
        image_ref=digest,
        source_ref=catalog.onboarding_source_ref if catalog else None,
        file_hash=catalog.file_hash if catalog else None,
        size_bytes=catalog.size_bytes if catalog else None,
        runtime=runtime,
        created_at=datetime.now(UTC),
    )
    if lease.private_model is not None:
        pin = lease.private_model
        target = pin["target"]
        job = job.model_copy(update={
            "catalog_id": f"private-{uuid.UUID(pin['validation_id']).hex}",
            "source_ref": f"hmblob:{target['revision_id']}",
            "image_ref": target["runtime_image"], "runtime": target["runtime"],
            "file_hash": f"sha256:{target['file_sha256']}", "size_bytes": target["size_bytes"],
        })
    return store.add_pending_start_once(job)


async def _reload_private_pending_starts(store: HypermeshStore, lease: Lease) -> None:
    """Read persisted pending starts for a private lease's host.

    A start queued by an operator request or another replica is only visible
    after this read; without it a second start would be queued.
    """

    if lease.private_model is None or lease.device_id is None:
        return
    queued_on = store.devices_for(lease.tenant_id).get(lease.device_id)
    if queued_on is not None:
        from hypermesh_service.private_models.renter import refresh_device_jobs
        await refresh_device_jobs(store, queued_on)


async def enqueue_lease_start_when_fresh(store: HypermeshStore, lease: Lease) -> CertJob:
    """Lease start after one heartbeat of grace. A pending start is unchanged.

    Payment handling does not call this. A stale host there stays ``paid``.
    A supervisor refusal stays a 409 conflict.
    """

    await _reload_private_pending_starts(store, lease)
    pending = [
        job
        for job in store.jobs_for(lease.tenant_id).values()
        if job.kind is JobKind.LEASE_START
        and job.lease_id == lease.id
        and job.status is JobStatus.PENDING
        and _start_matches_private_pin(job, lease)
    ]
    if pending:
        return pending[0]
    device = (
        store.devices_for(lease.tenant_id).get(lease.device_id)
        if lease.device_id is not None
        else None
    )
    if device is not None and device_is_heartbeat_stale(store, device):
        if should_wait_for_heartbeat(store, device):
            note_host_selection("grace_wait")
            await await_grace_window(store, lease.tenant_id, [device.id])
            device = (
                store.devices_for(lease.tenant_id).get(lease.device_id)
                if lease.device_id is not None
                else None
            )
        if device is not None and device_is_heartbeat_stale(store, device):
            raise HostUnavailableTransient(retry_after_s())
    try:
        return _enqueue_lease_start(store, lease)
    except HTTPException as exc:
        if exc.detail == LEASE_START_STALE:
            raise HostUnavailableTransient(retry_after_s()) from exc
        raise


JobInsert = Callable[[CertJob], None]


def enqueue_lease_stop(
    store: HypermeshStore, lease: Lease, *, insert: JobInsert | None = None
) -> CertJob | None:
    """Enqueue lease_stop on the same agent-jobs channel as sell_pause.

    Writes ``store.jobs`` / GET ``/agent/jobs``. Does not end the lease.
    Host must report the result. Missing device_id returns None. ``insert``,
    when given, stores a new job instead of a plain write (it may refuse by
    raising, and then nothing is written).
    """

    return _enqueue_lease_stop(store, lease, insert=insert)


def _enqueue_lease_stop(
    store: HypermeshStore, lease: Lease, *, insert: JobInsert | None = None
) -> CertJob | None:
    if lease.device_id is None:
        return None
    pending = [
        job
        for job in store.jobs_for(lease.tenant_id).values()
        if job.kind is JobKind.LEASE_STOP
        and job.lease_id == lease.id
        and job.status is JobStatus.PENDING
    ]
    if pending and insert is not None:
        return pending[0]
    job = CertJob(
        id=uuid.uuid4(),
        tenant_id=lease.tenant_id,
        device_id=lease.device_id,
        kind=JobKind.LEASE_STOP,
        lease_id=lease.id,
        created_at=datetime.now(UTC),
    )
    if insert is not None:
        insert(job)
    else:
        return store.add_stop_once(job)
    return job


SELL_SUPERSEDED_REASON = "sell request superseded by a newer request"


def enqueue_sell_pause(
    store: HypermeshStore,
    *,
    tenant_id: uuid.UUID,
    device_id: uuid.UUID,
    until: datetime | None = None,
    insert: JobInsert | None = None,
) -> CertJob:
    """Enqueue sell_pause on the same agent-jobs channel as lease_stop.

    Writes ``store.jobs`` / GET ``/agent/jobs``. Not a second bus. Not path_b.
    Does not apply sell posture. Host must report sell_state on the result.
    The most recent owner request wins: a pending sell_pause with a different
    ``until`` (including none) is closed and a new job is created, and results
    for closed jobs are ignored. ``insert``, when given, stores the new job
    before anything is closed; it may refuse by raising, and then nothing is
    written.
    """

    # Experimental identities remain paused; timed pauses must not become a resume.
    from hypermesh_service.experimental_classes import require_qualified_class
    device = store.devices_for(tenant_id).get(device_id)
    if device is not None:
        require_qualified_class(device.class_id)
    # Read persisted rows so a request handled by another replica is seen.
    store.reload_host_eligibility(tenant_id, tables=("jobs",))
    pending = [
        job
        for job in store.jobs_for(tenant_id).values()
        if job.kind is JobKind.SELL_PAUSE
        and job.device_id == device_id
        and job.status is JobStatus.PENDING
    ]
    keep = next((job for job in pending if job.until == until), None)
    created = None
    if keep is None and insert is not None:
        created = CertJob(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            device_id=device_id,
            kind=JobKind.SELL_PAUSE,
            until=until,
            created_at=datetime.now(UTC),
        )
        insert(created)
    now = datetime.now(UTC)
    for job in pending:
        if job is keep:
            continue
        # The Host may already hold this payload. Close it instead of changing
        # it in place, so its late result cannot overwrite the newer request.
        store.jobs_for(tenant_id)[job.id] = job.model_copy(
            update={
                "status": JobStatus.FAILED,
                "completed_at": now,
                "dispatch_skip_reason": SELL_SUPERSEDED_REASON,
            }
        )
    if keep is not None:
        return keep
    if created is not None:
        return created
    job = CertJob(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        device_id=device_id,
        kind=JobKind.SELL_PAUSE,
        until=until,
        created_at=datetime.now(UTC),
    )
    store.jobs_for(tenant_id)[job.id] = job
    return job


def enqueue_sell_resume(
    store: HypermeshStore,
    *,
    tenant_id: uuid.UUID,
    device_id: uuid.UUID,
    now: datetime | None = None,
) -> CertJob:
    """Resume selling with a sell_pause that ends now.

    The Host treats a pause whose ``until`` is not after its clock as a
    resume. Hosts that predate that rule store the ended pause and return to
    selling on their next posture check. No new job kind, so published job
    events are unchanged.
    """

    return enqueue_sell_pause(
        store,
        tenant_id=tenant_id,
        device_id=device_id,
        until=now or datetime.now(UTC),
    )


def _result_image_hash(image_hash: str | None) -> str:
    """Job result field. Empty is fail-closed. A hash is never synthesized."""

    return (image_hash or "").strip()


def _is_oci_image_ref(value: str) -> bool:
    """True for container refs (registry/name@sha256:…). GGUF hashes are not this."""

    digest = _result_image_hash(value)
    if not digest:
        return False
    if "/" in digest and "@sha256:" in digest:
        return True
    lowered = digest.lower()
    return lowered.startswith(("ghcr.io/", "docker.io/", "oci://"))


def _gguf_stamp_hash(image_hash: str | None, *refuse: str | None) -> str:
    """GGUF content digest only. Empty if the value is OCI or a refused pin."""

    digest = _result_image_hash(image_hash)
    if not digest or _is_oci_image_ref(digest):
        return ""
    blocked = {_result_image_hash(item) for item in refuse}
    blocked.discard("")
    if digest in blocked:
        return ""
    return digest


def _catalog_id_from_lease_start(store: HypermeshStore, tenant_id: uuid.UUID, job) -> str | None:
    """Catalog id from the lease_start job, else the lease. Never synthesized."""

    catalog_id = (job.catalog_id or "").strip() or None
    if catalog_id:
        return catalog_id
    if job.lease_id is None:
        return None
    live = store.leases_for(tenant_id).get(job.lease_id)
    if live is None:
        return None
    return (live.catalog_id or "").strip() or None


def write_loaded_from_lease_start(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    device: Device,
    catalog_id: str,
) -> Device:
    """On lease_start success, write loaded_* so P2 match is not seed-only.

    Sets ``loaded_catalog_id`` from the lease and ``loaded_instance_state=green``.
    Leaves ``path_b_state`` and ``enrolled`` unchanged. Does not invent digests.
    """

    updated = device.model_copy(
        update={
            "loaded_catalog_id": catalog_id,
            "loaded_instance_state": LoadedInstanceState.GREEN,
        }
    )
    store.devices_for(tenant_id)[updated.id] = updated
    return updated


def stamp_catalog_from_lease_start(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    device: Device,
    image_hash: str,
    catalog_id: str | None = None,
    job_image_ref: str | None = None,
) -> None:
    """Persist llama-3.1-8b-q4 file_hash from soak / lease_start.

    Requires a non-empty job-result ``image_hash`` (GGUF / model content
    digest). Does not write ``image_ref``, ``certified``, or
    ``tokens_per_sec``. Those come from the cert scorecard. Do not stamp
    from Path B / host OS ``image_hash``, job-body ``image_ref``, or
    heartbeat ``loaded_model_hash``. Never synthesize a hash. Do not put an
    OCI ref into ``file_hash``.
    """

    catalog = store.catalog_for(tenant_id)
    sku = catalog_id or device.loaded_catalog_id or CATALOG_LLAMA_8B
    entry = catalog.get(sku) or catalog.get(CATALOG_LLAMA_8B)
    if entry is None or entry.class_id != device.class_id:
        return
    # Soft B leftover: Host may echo job.image_ref (OCI) as result image_hash.
    image_hash = _gguf_stamp_hash(image_hash, job_image_ref, entry.image_ref)
    if not image_hash:
        return
    if entry.file_hash:
        return
    catalog[entry.id] = entry.model_copy(update={"file_hash": image_hash})


def revoke_lease_ticket(store: HypermeshStore, tenant_id: uuid.UUID, lease_id: uuid.UUID) -> None:
    """Stop honoring the grant. Does not add/drop the host WireGuard peer."""

    store.tickets_for(tenant_id).pop(lease_id, None)
    store.revoked_tickets_for(tenant_id).add(lease_id)
    start = store.lease_start_job(tenant_id, lease_id)
    if start is not None and start.ticket:
        store.jobs_for(tenant_id)[start.id] = start.model_copy(update={"ticket": None})


LEASE_RENEW_NOT_ACTIVE = "only an active lease can be renewed"
LEASE_RENEW_REVOKED = "revoked ticket cannot be renewed"
LEASE_RENEW_NO_TICKET = "active ticket required to renew reserved_hours"
LEASE_RENEW_NO_TUNNEL = "tunnel required to reissue ticket"
LEASE_RENEW_PAID = "a paid lease cannot be extended; open a new lease for more hours"
_RESERVED_HOURS_MAX = 24 * 30


def lease_is_paid(lease: Lease) -> bool:
    """True when a payment backs this lease's reserved window."""

    return lease.accounting_ref is not None or lease.billing_record_id is not None or (lease.gross_cents or 0) > 0


def renew_lease(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    lease_id: uuid.UUID,
    *,
    reserved_hours: int,
    now: datetime | None = None,
) -> Lease:
    """Extend reserved_hours and reissue the ticket. Does not stop the host job.

    Only unpaid leases can be extended. A paid lease keeps the window its
    payment priced; the renter opens a new lease for more hours.
    """

    lease = store.leases_for(tenant_id).get(lease_id)
    if lease is None:
        raise HTTPException(status_code=404, detail="Lease not found")
    if lease.status is not LeaseStatus.ACTIVE:
        raise HTTPException(status_code=409, detail=LEASE_RENEW_NOT_ACTIVE)
    if lease.self_use:
        raise HTTPException(409, "Self-use cannot be extended; request a new one-hour lease")
    from hypermesh_service.startup_delegation import RULE
    if lease.ruleset_version == RULE:
        raise HTTPException(409, "A delegated TEST contract cannot be extended")
    if lease_is_paid(lease):
        # The USDC payment covers only the hours priced at create. Extending
        # the window would add unpaid hours and dilute the close prorate.
        raise HTTPException(status_code=409, detail=LEASE_RENEW_PAID)
    if lease_id in store.revoked_tickets_for(tenant_id):
        raise HTTPException(status_code=409, detail=LEASE_RENEW_REVOKED)
    if lease_id not in store.tickets_for(tenant_id):
        raise HTTPException(status_code=409, detail=LEASE_RENEW_NO_TICKET)
    tunnel = store.tunnel_for_lease(tenant_id, lease_id)
    if tunnel is None:
        raise HTTPException(status_code=409, detail=LEASE_RENEW_NO_TUNNEL)
    clock = now if now is not None else datetime.now(UTC)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=UTC)
    added = max(1, min(int(reserved_hours), _RESERVED_HOURS_MAX))
    requested_expiry = clock + timedelta(hours=min(lease.reserved_hours + added, _RESERVED_HOURS_MAX))
    if lease.contract_id is None or lease.contract_until is None or lease.contract_until < requested_expiry:
        raise HTTPException(409, "Renewal requires renewed owner or operator authority")
    updated = lease.model_copy(
        update={
            "reserved_hours": min(lease.reserved_hours + added, _RESERVED_HOURS_MAX),
        }
    )
    store.leases_for(tenant_id)[lease.id] = updated
    issued = _issue_active_ticket(store, updated, tunnel, now=clock)
    if issued is None:
        raise HTTPException(status_code=409, detail=LEASE_RENEW_NO_TUNNEL)
    record_lease_audit(store, updated, reason="renewed", now=clock)
    return updated


def expire_due_tickets(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    now: datetime | None = None,
) -> list[uuid.UUID]:
    """Drop expired tickets and enqueue lease_stop. Host peer stays allocated."""

    clock = now if now is not None else datetime.now(UTC)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=UTC)
    expired: list[uuid.UUID] = []
    for issued in list(store.tickets_for(tenant_id).values()):
        exp = issued.exp
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=UTC)
        if exp > clock:
            continue
        expired.append(issued.lease_id)
        lease = store.leases_for(tenant_id).get(issued.lease_id)
        revoke_lease_ticket(store, tenant_id, issued.lease_id)
        revoke_tunnels_for_lease(store, tenant_id, issued.lease_id)
        if lease is not None:
            _enqueue_lease_stop(store, lease)
    return expired


def _prepare_active_ticket(
    store: HypermeshStore,
    lease: Lease,
    tunnel: Tunnel,
    *,
    now: datetime | None = None,
) -> IssuedTicket | None:
    if lease.device_id is None:
        return None
    gateway = store.primary_gateway(lease.tenant_id)
    if gateway is None:
        return None
    clock = now if now is not None else datetime.now(UTC)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=UTC)
    cited = lease
    if cited.contract_id is None or cited.contract_until is None:
        return None
    exp = min(clock + timedelta(hours=cited.reserved_hours), cited.contract_until)
    if exp <= clock:
        return None
    purpose = normalize_ticket_purpose(cited.purpose)
    from hypermesh_service.ticket_signing import sign_ticket
    from hypermesh_service.startup_delegation import RULE, beneficiary, enabled
    recipient = cited.tenant_id
    if cited.ruleset_version == RULE:
        scope = beneficiary(cited)
        if scope is None or not enabled() or tunnel.assigned_gateway_id != gateway.id:
            return None
        recipient = scope.tenant
    token = sign_ticket(
        TicketClaims(
            lease_id=cited.id,
            device_id=cited.device_id,
            gateway_id=gateway.id,
            client_address=tunnel.client_address,
            status=TICKET_STATUS_ACTIVE,
            exp=exp,
            purpose=purpose,
            tenant_id=recipient,
            contract_id=cited.contract_id,
        )
    )
    issued = IssuedTicket(
        lease_id=cited.id,
        device_id=cited.device_id,
        assigned_gateway_id=gateway.id,
        client_address=tunnel.client_address,
        status=TICKET_STATUS_ACTIVE,
        exp=exp,
        ticket=token,
        purpose=purpose,
    )
    return issued


def _publish_active_ticket(store: HypermeshStore, lease: Lease, issued: IssuedTicket) -> None:
    from hypermesh_service.meter_gateway import bound_intent
    bound_intent(lease, issued.assigned_gateway_id)
    store.tickets_for(lease.tenant_id)[lease.id] = issued
    if lease.private_model is None:
        # A private lease closed by its revision's lifecycle stays revoked.
        store.revoked_tickets_for(lease.tenant_id).discard(lease.id)
    start = store.lease_start_job(lease.tenant_id, lease.id)
    if start is not None:
        store.jobs_for(lease.tenant_id)[start.id] = start.model_copy(update={"ticket": issued.ticket})


def _issue_active_ticket(
    store: HypermeshStore,
    lease: Lease,
    tunnel: Tunnel,
    *,
    now: datetime | None = None,
) -> IssuedTicket | None:
    issued = _prepare_active_ticket(store, lease, tunnel, now=now)
    if issued is not None:
        _publish_active_ticket(store, lease, issued)
    return issued


def _activation_authority_expired(lease: Lease) -> bool:
    return lease.contract_id is None or lease.contract_until is None or lease.contract_until <= datetime.now(UTC)


async def _fail_activation_authority(store, lease, payment):
    if lease.billing_record_id is not None and payment is None:
        raise HTTPException(503, "Payment owner required to settle unstarted authority failure")
    # Use the existing failure claim and stable failed_at settlement. A failed
    # provider call retains the claim so the next activation/stop can retry it.
    return await fail_lease(store, lease.tenant_id, lease.id,
        reason="contract_authority_expired", payment=payment, stop_before_settlement=True)


async def maybe_activate_lease(store: HypermeshStore, tenant_id: uuid.UUID, lease_id: uuid.UUID, *, reauthenticate=None, payment: PaymentClient | None = None) -> Lease | None:
    store.reload_host_eligibility(tenant_id, tables=("leases",))
    lease = store.leases_for(tenant_id).get(lease_id)
    if lease is None or lease.status is not LeaseStatus.STARTING:
        return lease
    if lease.failed_at is not None:
        if lease.activated_at is None:
            return await _fail_activation_authority(store, lease, payment)
        return lease
    refuse_unverified_protected_lease(lease)
    if _activation_authority_expired(lease):
        return await _fail_activation_authority(store, lease, payment)
    device = store.devices_for(tenant_id).get(lease.device_id)
    if device is not None and device.reboot_required:
        return lease
    tunnel = store.tunnel_for_lease(tenant_id, lease.id)
    start = store.lease_start_job(tenant_id, lease.id)
    if lease.private_model is not None:
        from hypermesh_service.private_models.renter import refresh_start_job
        start = await refresh_start_job(store, tenant_id, lease.id, private_model=lease.private_model, device_id=lease.device_id)
    if tunnel is None or not tunnel.ack_applied or tunnel.status is not TunnelStatus.ALLOCATED:
        return lease
    if start is None or start.status is not JobStatus.PASSED or not _result_image_hash(
        start.image_hash
    ):
        return lease
    if lease.private_model is not None:
        from hypermesh_service.private_models.renter import authorize_lease
        await authorize_lease(tenant_id, lease.id, require_download=False)
        if reauthenticate is None:
            raise HTTPException(403, "Private lease activation requires fresh device authentication")
        await reauthenticate()
    if lease.private_model is not None and (
        not _start_matches_private_pin(start, lease)
        or _result_image_hash(start.image_hash) not in (
            lease.private_model["target"]["file_sha256"],
            "sha256:" + lease.private_model["target"]["file_sha256"],
        )
    ):
        return lease
    from hypermesh_service.accounting import for_lease
    accounting = for_lease(store, lease)
    if accounting is not None:
        await accounting.authorize(lease)
    # Signing can fail because runtime configuration is unavailable. Prepare the
    # ticket before claiming ACTIVE so a later host acknowledgement can retry.
    clock = datetime.now(UTC)
    from hypermesh_service import startup_delegation
    if lease.ruleset_version == startup_delegation.RULE:
        if not await startup_delegation.authorized(store, lease, clock):
            return await _fail_activation_authority(store, lease, payment)
    issued = _prepare_active_ticket(store, lease, tunnel, now=clock)
    if issued is None:
        return await _fail_activation_authority(store, lease, payment)
    won = store.claim_lease_transition(
        tenant_id,
        lease.id,
        expect_status=LeaseStatus.STARTING,
        status=LeaseStatus.ACTIVE,
        private_open=lease.private_model is not None,
        contract_live=True,
    )
    if not won:
        current = store.leases_for(tenant_id).get(lease_id)
        if current is not None and current.status is LeaseStatus.STARTING and _activation_authority_expired(current):
            return await _fail_activation_authority(store, current, payment)
        return current
    claimed = store.leases_for(tenant_id).get(lease_id)
    if (
        claimed is None
        or claimed.status is not LeaseStatus.ACTIVE
        or claimed.failed_at is not None
    ):
        return claimed
    from hypermesh_service.meter_gateway import bound_intent
    active = claimed.model_copy(update={"activated_at": clock,
        "creation_intent":bound_intent(claimed, issued.assigned_gateway_id)})
    _publish_active_ticket(store, active, issued)
    write_transition(store, "leases", active)
    record_lease_audit(store, active)
    record_lease("started")
    await _publish_lease_boundary(
        store,
        tenant_id=tenant_id,
        event_type=LEASE_STARTED_V1,
        payload=active.to_event_payload(),
    )
    return active


@dataclass(frozen=True)
class _EnvelopeView:
    decode_tok_s: float | None
    thermal_c: float | None


async def _compact_cert_band_ok(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    device: Device,
    job: CertJob,
    *,
    program: object | None = None,
) -> tuple[bool, str]:
    """Fail closed unless a timed scorecard sits inside the class envelope."""

    from hypermesh_service.envelope_band import within_class_band
    from hypermesh_service.program_client import resolve_program_client

    from hypermesh_service.lab_reports import SUSTAINED_PROTOCOLS

    if job.suite_id in SUSTAINED_PROTOCOLS:
        from hypermesh_service.sustained_certification import band
        return await band(store, device, job, resolve_program_client(program))
    catalog_id = (job.catalog_id or "").strip()
    if not catalog_id:
        return False, "no catalog_id"
    cards = [
        row
        for row in store.scorecards_for(tenant_id).values()
        if row.device_id == device.id and row.catalog_id == catalog_id
    ]
    cards.sort(key=lambda row: row.recorded_at, reverse=True)
    if not cards:
        return False, "no timed sample"
    sample = cards[0]
    if device.observed_environment_hash is not None and (
        sample.environment_hash != job.environment_hash or sample.certification_job_id != job.id or sample.recorded_at < job.created_at
    ):
        return False, "sample is not from this environment and certification run"
    client = resolve_program_client(program)  # type: ignore[arg-type]
    raw = await client.envelope_for(
        tenant_id=tenant_id,
        class_id=device.class_id,
        catalog_id=catalog_id,
    )
    envelope = None
    if isinstance(raw, dict):
        decode = raw.get("decode_tok_s")
        thermal = raw.get("thermal_c")
        envelope = _EnvelopeView(
            decode_tok_s=float(decode) if decode is not None else None,
            thermal_c=float(thermal) if thermal is not None else None,
        )
    verdict = within_class_band(
        decode_tok_s=sample.decode_tok_s,
        thermal_c=sample.thermal_c,
        envelope=envelope,
    )
    return verdict.ok, verdict.reason


async def _maybe_report_admission_sandbox(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    job: CertJob,
    *,
    passed: bool,
    egress_ok: bool | None,
    egress_reason: str | None,
    program: object,
) -> None:
    """When a path_b soak catalog carries admission_id, hop the sandbox report."""

    from hypermesh_service.lab_reports import admission_assignment
    assignment = admission_assignment(job)
    if assignment is None:
        return
    evidence = job.sandbox_result
    if evidence is None or job.completed_at is None:
        raise HTTPException(503, "Assigned sandbox result evidence unavailable")
    report = getattr(program, "record_admission_sandbox", None)
    if report is None or not await report(
        tenant_id=tenant_id, admission_id=uuid.UUID(assignment["admission_id"]),
        assignment=assignment, measured_at=job.completed_at.isoformat(),
        soak_passed=job.status is JobStatus.PASSED,
        egress_ok=evidence["egress_ok"], egress_reason=evidence["egress_reason"],
    ):
        raise HTTPException(503, "Assigned sandbox report not acknowledged")


async def replay_stop_settlement(
    store: HypermeshStore, tenant_id: uuid.UUID, lease_id: uuid.UUID | None, *, payment: PaymentClient | None
) -> None:
    """Finish a public or private lease whose stop already passed.

    The stop result is recorded before the lease is settled, so a transient
    payment failure leaves the lease claimed but unsettled (or still live). A
    duplicate of the same passed result calls this to retry it; a lease that is
    already settled is left alone.
    """

    if lease_id is None:
        return
    store.reload_host_eligibility(tenant_id, tables=("leases",))
    lease = store.leases_for(tenant_id).get(lease_id)
    if lease is None:
        return
    live = {LeaseStatus.PAID, LeaseStatus.STARTING, LeaseStatus.ACTIVE, LeaseStatus.SUSPENDED}
    if lease.private_model is None:
        if _renter_close_unsettled(lease) or lease.status in live:
            if lease.failed_at is not None:
                await fail_lease(store, tenant_id, lease_id, reason="recorded_failure", payment=payment, stop_completed=True)
            else:
                await _complete_lease_window(store, lease, payment=payment, stop_completed=True)
        return
    if _renter_close_unsettled(lease) or lease.status in live:
        await cancel_renter_lease(
            store, tenant_id, lease_id, payment=payment, reason="private_model_closed", stop_completed=True,
        )


async def replay_private_stop_settlement(store, tenant_id, lease_id, *, payment):
    """Compatibility hook for the private job-result acknowledgment path."""
    return await replay_stop_settlement(store, tenant_id, lease_id, payment=payment)


async def _finish_job_result_effects(store, tenant_id, result, *, program=None, egress_ok=None, egress_reason=None):
    from hypermesh_service.program_client import resolve_program_client

    latest = store.jobs_for(tenant_id).get(result.id, result)
    if latest.kind is JobKind.PATH_B:
        await _maybe_report_admission_sandbox(
            store,
            tenant_id,
            latest,
            passed=latest.status is JobStatus.PASSED,
            egress_ok=egress_ok,
            egress_reason=egress_reason,
            program=resolve_program_client(program),  # type: ignore[arg-type]
        )
    return store.jobs_for(tenant_id).get(result.id, latest)


async def _apply_certification_result(store, tenant_id, job, *, passed, image_hash, unbenchable_reason=None,
    environment_hash=None, payment=None, program=None, egress_ok=None, egress_reason=None):
    from hypermesh_service.events import CERT_PATH_B_FAILED_V1, CERT_PATH_B_PASSED_V1

    from hypermesh_service.fleet_benchmarks import fleet_job

    managed = fleet_job(job)
    if job.result_effects_completed_at is not None:
        return job
    from hypermesh_service.lab_reports import unbound_admission_job
    if unbound_admission_job(store, tenant_id, job):
        raise HTTPException(409, "Legacy upload job requires an assigned quarantine retry")
    store.reload_host_eligibility(tenant_id, tables=("scorecards", "leases"))
    device = store.devices_for(tenant_id).get(job.device_id)
    if device is None:
        raise HTTPException(404, "Device not found")
    if managed:
        from hypermesh_service.fleet_benchmarks import record_result

        return record_result(store, device, job, passed=passed, image_hash=_result_image_hash(image_hash),
                             environment_hash=environment_hash, unbenchable_reason=unbenchable_reason)
    if job.status is JobStatus.PENDING:
        now = datetime.now(UTC)
        job = job.model_copy(update={"sandbox_result": {
            "egress_ok": egress_ok, "egress_reason": egress_reason}})
        result_hash = _result_image_hash(image_hash)
        if device.observed_environment_hash is not None and (
            not job.environment_hash or environment_hash != job.environment_hash
            or environment_hash != device.observed_environment_hash
            or (device.environment_changed_at is not None and job.created_at < device.environment_changed_at)
        ):
            # Unbound evidence authorizes no host-state or settlement effect.
            job = job.model_copy(update={"status": JobStatus.FAILED, "completed_at": now,
                "image_hash": result_hash or None,
                "dispatch_skip_reason": "Certification result outside assigned environment"})
            store.jobs_for(tenant_id)[job.id] = job
            latest = await _finish_job_result_effects(store, tenant_id, job,
                program=program, egress_ok=egress_ok, egress_reason=egress_reason)
            completed = latest.model_copy(update={"result_effects_completed_at": datetime.now(UTC)})
            store.jobs_for(tenant_id)[job.id] = completed
            return completed
        missing_hash = passed and (not result_hash or (job.lab_binding is not None
            and job.lab_binding.get("admission_id") is not None
            and result_hash != job.lab_binding.get("file_hash")))
        passed = passed and not missing_hash
        if not passed and unbenchable_reason:
            job = job.model_copy(update={"dispatch_skip_reason": "unbenchable:" + unbenchable_reason})
        rejection_reason = ""
        if passed and job.kind is JobKind.COMPACT_CERT:
            passed, rejection_reason = await _compact_cert_band_ok(store, tenant_id, device, job, program=program)
        job = job.model_copy(update={
            "status": JobStatus.PASSED if passed else JobStatus.FAILED,
            "completed_at": now, "image_hash": result_hash or None,
            "dispatch_skip_reason": "Certification result missing required image hash" if missing_hash else
                (f"Certification rejected: {rejection_reason}" if not passed and rejection_reason else job.dispatch_skip_reason),
        })
        write_transition(store, "jobs", job)
    # A terminal row without the completion marker resumes unfinished effects.
    # The stored verdict and acceptance time are authoritative on every retry.
    now = job.completed_at
    if now is None:
        raise HTTPException(409, "Terminal certification has no result timestamp")
    passed = job.status is JobStatus.PASSED
    stale = job.dispatch_skip_reason in {"Software changed before certification completed",
        "Certification result outside assigned environment"}
    missing_hash = job.dispatch_skip_reason == "Certification result missing required image hash"
    if not stale and not missing_hash:
        same_environment = device.observed_environment_hash is None or (
            job.environment_hash == device.observed_environment_hash
            and (device.environment_changed_at is None or job.created_at >= device.environment_changed_at))
        if passed and same_environment and (device.last_path_b_at is None or device.last_path_b_at <= now):
            device = device.model_copy(update={
                "last_path_b_at": now,
                "path_b_state": PathBState.GREEN,
                "certified_environment_hash": job.environment_hash,
                "last_image_hash": job.image_hash or device.last_image_hash,
            })
            store.devices_for(tenant_id)[device.id] = device

        if not passed and job.lease_id is not None:
            await fail_lease(store, tenant_id, job.lease_id,
                reason="path_b_failed" if job.kind is JobKind.PATH_B else "compact_cert_failed",
                payment=payment, failed_at=now)
    latest = await _finish_job_result_effects(store, tenant_id, job,
        program=program, egress_ok=egress_ok, egress_reason=egress_reason)
    completed = latest.model_copy(update={"result_effects_completed_at": datetime.now(UTC)})
    store.jobs_for(tenant_id)[job.id] = completed
    return completed



async def settle_failed_start(store, tenant_id, job, *, payment=None):
    """Retry settlement from a recorded failed start and fresh owner state."""
    if job.kind is not JobKind.LEASE_START or job.status is not JobStatus.FAILED or job.lease_id is None:
        return
    store.reload_host_eligibility(tenant_id, tables=("leases",))
    live = store.leases_for(tenant_id).get(job.lease_id)
    if live is not None and live.status is LeaseStatus.STARTING:
        await fail_lease(store, tenant_id, live.id, reason="host_start_failed", payment=payment)


async def apply_job_result(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    job,
    *,
    passed: bool,
    image_hash: str | None,
    sell_state: SellState | None = None,
    until: datetime | None = None,
    result_device_id: uuid.UUID | None = None,
    egress_ok: bool | None = None,
    egress_reason: str | None = None,
    payment: PaymentClient | None = None,
    program: object | None = None,
    reauthenticate=None,
    unbenchable_reason: str | None = None,
    environment_hash: str | None = None,
):
    store.reload_host_eligibility(tenant_id, tables=("jobs",))
    job = store.jobs_for(tenant_id).get(job.id, job)
    if job.dispatch_skip_reason in (
        SELL_SUPERSEDED_REASON, "Certification assignment lacked admission binding",
    ):
        return job
    if job.kind in {JobKind.COMPACT_CERT, JobKind.PATH_B}:
        return await _apply_certification_result(store, tenant_id, job, unbenchable_reason=unbenchable_reason,
            passed=passed, image_hash=image_hash, environment_hash=environment_hash,
            payment=payment, program=program, egress_ok=egress_ok, egress_reason=egress_reason)
    now = datetime.now(UTC)
    result_hash = _result_image_hash(image_hash)
    needs_result_hash = job.kind in {
        JobKind.PATH_B,
        JobKind.COMPACT_CERT,
        JobKind.LEASE_START,
    }
    hash_missing = bool(needs_result_hash and passed and not result_hash)
    if hash_missing:
        passed = False
    if job.kind is JobKind.SELL_PAUSE:
        if sell_state is None:
            raise HTTPException(
                status_code=400,
                detail="sell_pause result requires sell_state from Host",
            )
        if result_device_id is not None and result_device_id != job.device_id:
            raise HTTPException(status_code=400, detail="device_id does not match job")
        # Enqueue is not an apply. passed=true without a Host sell_state is rejected above.
        if passed and sell_state is SellState.NA:
            raise HTTPException(
                status_code=400,
                detail="sell_pause passed cannot use sell_state n/a",
            )
    if passed and job.kind is JobKind.LEASE_START:
        entry = store.catalog_for(tenant_id).get(job.catalog_id or CATALOG_LLAMA_8B)
        expected = job.file_hash or (entry.file_hash if entry else None)
        if expected and result_hash != expected:
            passed = False
    status = JobStatus.PASSED if passed else JobStatus.FAILED
    updates: dict[str, object] = {
        "status": status,
        "completed_at": now,
        "image_hash": result_hash or None,
    }
    if job.kind is JobKind.SELL_PAUSE:
        updates["sell_state"] = sell_state
        if until is not None:
            updates["until"] = until
    updated = job.model_copy(update=updates)
    if (job.source_ref or "").startswith("hmblob:"):
        won, current = store.claim_job_result(tenant_id, job.id, updates)
        if current is None:
            raise HTTPException(404, "Private job disappeared while reporting")
        if not won:
            await settle_failed_start(store, tenant_id, current, payment=payment)
            return current
        updated = current
    else:
        if hash_missing:
            store.jobs_for(tenant_id)[job.id] = updated
        else:
            write_transition(store, "jobs", updated)
    device = store.devices_for(tenant_id).get(job.device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found")

    async def _finish(result: CertJob) -> CertJob:
        return await _finish_job_result_effects(store, tenant_id, result,
            program=program, egress_ok=egress_ok, egress_reason=egress_reason)

    if hash_missing:
        # Fail the job only. Do not stamp, activate, issue a ticket, or invent a hash.
        return await _finish(updated)

    if job.kind is JobKind.SELL_PAUSE:
        # Record Host-reported posture only. Never copy path_b_state into sell_state.
        device = device.model_copy(
            update={
                "sell_state": sell_state,
            }
        )
        store.devices_for(tenant_id)[device.id] = device
        return updated

    if job.kind is JobKind.LEASE_START:
        # Soft B: stamp GGUF only. Never copy job.image_ref / OCI into file_hash.
        stamp_hash = _gguf_stamp_hash(result_hash, job.image_ref)
        if passed and stamp_hash and not (job.source_ref or "").startswith("hmblob:"):
            stamp_catalog_from_lease_start(
                store,
                tenant_id,
                device,
                stamp_hash,
                catalog_id=job.catalog_id,
                job_image_ref=job.image_ref,
            )
        if passed:
            catalog_id = _catalog_id_from_lease_start(store, tenant_id, job)
            if catalog_id:
                write_loaded_from_lease_start(store, tenant_id, device, catalog_id)
        if passed and job.lease_id is not None:
            await maybe_activate_lease(store, tenant_id, job.lease_id, reauthenticate=reauthenticate, payment=payment)
        else:
            await settle_failed_start(store, tenant_id, updated, payment=payment)
        return store.jobs_for(tenant_id).get(updated.id, updated)

    if job.kind is JobKind.LEASE_STOP:
        # Open pin: clean stop — loaded_* stays. Certification of a successful
        # load, not occupancy. Clearing would 409 the next P2 create-lease.
        if job.lease_id is not None:
            live = store.leases_for(tenant_id).get(job.lease_id)
            revoke_tunnels_for_lease(store, tenant_id, job.lease_id)
            revoke_lease_ticket(store, tenant_id, job.lease_id)
            if passed and live is not None and live.failed_at is None:
                from hypermesh_service.meter_gateway import drain
                await drain(store, live)
            if live is not None and live.status in {
                LeaseStatus.PAID,
                LeaseStatus.STARTING,
                LeaseStatus.ACTIVE,
                LeaseStatus.SUSPENDED,
            }:
                if live.failed_at is not None:
                    await fail_lease(store, tenant_id, live.id, reason="recorded_failure", payment=payment, stop_completed=passed)
                elif passed and live.private_model is not None:
                    # Lifecycle closure stopped a private lease: settle it like a
                    # renter close, refunding undelivered time and owing the host
                    # for delivered time, instead of only marking it ended.
                    await cancel_renter_lease(
                        store, tenant_id, live.id, payment=payment, reason="private_model_closed", stop_completed=True,
                    )
                elif passed:
                    await _complete_lease_window(store, live, payment=payment, stop_completed=True)
                else:
                    await fail_lease(
                        store,
                        tenant_id,
                        live.id,
                        reason="lease_stop_failed",
                        payment=payment,
                        failed_at=now,
                    )
        return await _finish(updated)

    if job.kind is JobKind.LAB_PULL:
        # Host verified the pinned hash locally. No path_b stamp. No catalog tag.
        return updated

    if job.kind is not JobKind.INSTANCE_CHECK:
        return updated

    if not passed:
        device = device.model_copy(update={"loaded_instance_state": LoadedInstanceState.FAILED})
        store.devices_for(tenant_id)[device.id] = device

        live = store.active_lease_on_device(tenant_id, device.id)
        if live is not None and live.kind is LeaseKind.P2_LOADED_MODEL:
            await fail_lease(
                store,
                tenant_id,
                live.id,
                reason="instance_check_failed",
                payment=payment,
                failed_at=now,
            )
        return updated

    device = device.model_copy(update={"loaded_instance_state": LoadedInstanceState.GREEN})
    store.devices_for(tenant_id)[device.id] = device
    return updated


def refuse_unverified_protected_lease(lease: Lease) -> None:
    """Approval records do not replace live observation/attestation enforcement."""
    if lease.protection_requirements:
        raise HTTPException(409, detail={"code": "protection_qualification_unavailable", "required_modes": [str(m) for m in lease.protection_requirements]})
