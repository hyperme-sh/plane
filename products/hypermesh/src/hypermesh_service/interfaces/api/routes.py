"""Hypermesh HTTP API under /api/v1/hypermesh."""

from __future__ import annotations

from hypermesh_service.lab_reports import SUSTAINED_PROTOCOLS
from hypermesh_service.meter_gateway import selection as digest_meter_selection
from hypermesh_service.key_registry_auth import require_key_registry, require_key_registry_tenant

import logging
import hmac
import base64
import binascii
import os
import uuid
from controlplane_api.config import settings
from controlplane_identity.internal_token import request_has_internal_token
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool


from hypermesh_service.token_attempts import FinalUsage, TokenReservation, accounting
from hypermesh_service.aiuditor_writer import require_inbound_writer
from hypermesh_service.experimental_classes import (
    DARWIN_LAB_CLASS_ID, HALO_VULKAN_CLASS_ID, experimental_enrollment_enabled,
    halo_vulkan_test_enabled, require_experimental_admission,
)
from hypermesh_service.host_tickets import present_host_tickets
from hypermesh_service.domain.models import (
    placement_blocked,
    GatewayPublicKey,
    AgentEnrollRequest,
    AgentEnrollResponse,
    CallerHostOrg,
    HostWorkload,
    AgentHeartbeatRequest,
    AgentHeartbeatResponse,
    ExpectedBuildCommitUpdate,
    FleetHealthConfig,
    FleetHealthReport,
    AgentJob,
    AgentTunnelResponse,
    CatalogEntry,
    CatalogPromote,
    ScorecardRecord,
    ScorecardReport,
    CertJob,
    ChatCompletionRequest,
    Device,
    ProtectionMode,
    DeviceCreate,
    DeviceCreated,
    DeviceSiteBind,
    HostStatus,
    EnrollTokenRequest,
    EnrollTokenResponse,
    HardwareClass,
    INSTANCE_NOT_READY,
    PEER_PUBLIC_KEY_NOT_REGISTERED,
    PEER_PUBLIC_KEY_NOT_REGISTERED_DETAIL,
    TunnelSyncError,
    AuditorTicketCreate,
    IssuedTicket,
    PathBDeviceRuns,
    PathBRun,
    PathBState,
    SellState,
    PlaneRole,
    offers_model_lease,
    JobCreate,
    JobKind,
    JobStatus,
    JobResultBody,
    LabSoakCreate,
    LabSoakQueued,
    Lease,
    LeaseCreate,
    LeaseKind,
    LeaseRenew,
    LeaseStatus,
    LeaseViolate,
    PublicNode,
    RenterCatalogEntry,
    RenterHost,
    GatewayIssued,
    RouterKeyPropose,
    GatewayMetric,
    RouterMetricsBody,
    GatewayRecord,
    GatewayTicketPull,
    GatewayTicketRow,
    HostTicketPresenceList,
    MappedLeaseView,
    RenterKeyFingerprintIn,
    RenterKeyIndex,
    RenterKeyIndexEntry,
    GatewayTunnelResponse,
    SiteMachinePrincipal,
    SiteMachineToken,
    SiteOwnerAssign,
    SiteView,
    normalize_site_id,
    SiteMachineTokenCreate,
    SiteMachineTokenIssued,
    SiteMachineTokenPublic,
    TunnelAckBody,
    TunnelPeerPropose,
    TunnelStatus,
    DEVICE_SECRET_HEAD,
    GATEWAY_SECRET_HEAD,
    SITE_TOKEN_HEAD,
    device_secret_prefix,
    hash_device_secret,
    hash_enroll_token,
    hash_gateway_secret,
    hash_site_token,
    new_device_secret,
    new_enroll_token,
    new_gateway_secret,
    new_site_machine_token,
    gateway_secret_prefix,
    site_token_prefix,
    token_prefix,
)
from hypermesh_service.auditor_ticket import (
    issue_auditor_ticket,
    operator_user_id,
    require_auditor_ticket_actor,
)
from hypermesh_service.persist import WireGuardKeyConflict
from hypermesh_service.device_access import (
    caller_host_org,
    require_device_owner,
    require_device_writer,
)
from hypermesh_service import sites as site_owners
from hypermesh_service.sites import (
    SITE_NOT_FOUND,
    SITE_OWNER_CHANGED,
    UNKNOWN_ORGANIZATION,
    ensure_site,
    require_bindable,
    require_site_writer,
    resolve_site,
    site_view,
    stored_site,
)
from hypermesh_service.deenroll import deenroll_device
from hypermesh_service.events import DEVICE_ENROLLED_V1
from hypermesh_service.heartbeat_grace import (
    HostUnavailableTransient,
    note_heartbeat,
    notify_device_heartbeat,
)
from hypermesh_service.fleet_health import (
    attach_host_health,
    fleet_health_report,
    refresh_fleet_reads,
    heartbeat_health,
    require_fleet_health_reader,
    set_expected_build_commit,
)
from hypermesh_service.internal_auth import (
    require_lease_close,
    lease_reader_id,
    require_current_owner_or_internal,
    require_current_lease_close,
    require_internal_settle,
    require_owner_or_internal,
)
from hypermesh_service.lab_pull_disk import next_agent_job
from hypermesh_service.cert_workload import agent_workload
from hypermesh_service.lab_queue import queue_lab_soak_for_class
from hypermesh_service.lease_auth import (
    require_lease_create_principal,
    refuse_machine_renter_identity,
    current_billing_principal,
    resolve_renter_user_id,
)
from hypermesh_service.leases import (
    CODE_LEASE_CREATE_FAILED,
    HOST_PRECONDITION_CODES,
    LeasePrecondition,
    enqueue_lease_start_when_fresh,
    apply_job_result,
    apply_lease_violation,
    apply_payment_succeeded,
    cancel_renter_lease,
    complete_green_window,
    create_offered_lease,
    enqueue_lease_stop,
    export_lease_audit,
    enqueue_sell_pause,
    enqueue_sell_resume,
    list_public_nodes,
    list_renter_host_devices,
    maybe_activate_lease,
    renew_lease,
    to_renter_host,
)
from hypermesh_service.payment_client import payment_checkout_errors
from hypermesh_service.pricing_round import LatestPoolPrice, latest_pool_prices
from hypermesh_service.site_jobs import (
    SiteHostPosture,
    SiteJobCreate,
    SiteJobView,
    device_in_site,
    device_to_site_posture,
    enqueue_site_job,
    job_to_site_view,
    site_job_or_404,
)
from hypermesh_service.contract_client import (
    ContractClient,
    resolve_contract_client,
    misconfigured_contract_code,
)
from hypermesh_service.payment_client import PaymentClient
from hypermesh_service.certification_state import catalog_certification_state, pending_soak_catalog_ids
from hypermesh_service.domain.models import CatalogStatus
from hypermesh_service.catalog_pack import visible_catalog_row
from hypermesh_service.certified_pairs import (
    certified_catalog_ids_by_device,
    list_renter_catalog,
)
from hypermesh_service.path_b_reads import path_b_device_runs, path_b_run_from_job
from hypermesh_service.host_certification import (
    enqueue_compact_cert_job_async,
    enqueue_host_cert_job_async,
    enqueue_lab_envelope_job,
)
from hypermesh_service.read_cache import (
    InProcessTtlCache,
    cache_key,
    read_through,
    resolve_read_cache_max_entries,
    resolve_read_cache_ttl_s,
)
from hypermesh_service.scorecard import maybe_record_lab_envelope, record_agent_scorecard
from hypermesh_service.site_auth import bearer_secret, require_site_machine_token
from hypermesh_service.transactional_events import write_transition
from hypermesh_service.scoped_enrollment import (
    SERIAL_PREFIX as MANAGED_FLEET_SERIAL,
    ScopedEnrollment,
    enroll_scoped,
    managed_alias,
    remint_pending_token,
    require_managed_scope,
    validate_managed_serial,
)
from hypermesh_service.shared_capacity import checkout_capacity, require_shared_reservation
from hypermesh_service.store import HypermeshStore, new_seeded_store
from hypermesh_service.tenant import browse_tenant_id, require_enroll_tenant, require_tenant_id
from hypermesh_service.updates.source import (
    AgentUpdateResponse,
    ManifestRejected,
    ReleaseNotFound,
    UpdateRateLimited,
    UpdateSourceCoolingDown,
    UpdateSourceUnavailable,
)
from hypermesh_service.tunnels import registered_peer_public_key, revoke_expired_tunnels
from hypermesh_service import lab_controller
from hypermesh_service.enrollment_guard import note_enrollment
from prometheus_client import Counter

router = APIRouter(prefix="/hypermesh", tags=["hypermesh"])

@router.get("/checkout-principal")
async def checkout_principal(request: Request):
    require_inbound_writer(request)
    tenant_id = require_tenant_id(request)
    from hypermesh_service.startup_lease import TENANT as startup_tenant, OWNER as startup_owner
    if os.getenv("HYPERMESH_DEPLOYMENT_TIER") == "test" and tenant_id == startup_tenant:
        # Read-only identity lookup. Billing mutations always refuse this tenant.
        principal = require_lease_create_principal(request, tenant_id)
        if principal.kind != "tenant_session" or principal.sub != str(startup_owner):
            raise HTTPException(403, "Startup owner required")
        from hypermesh_service.organization_authority import identity_context
        renter = (await identity_context(principal.authorization, tenant_id, principal.sub)).user_id
        if renter != startup_owner:
            raise HTTPException(403, "Startup owner required")
    else:
        principal, renter = await current_billing_principal(request, tenant_id)
    await _refuse_banned_user(tenant_id, renter)
    return {"tenant_id": str(tenant_id), "renter_user_id": str(renter)}


logger = logging.getLogger(__name__)
_update_log = logging.getLogger("hypermesh_service.updates")
_UPDATE_REASONS = frozenset(
    {
        "artifact",
        "artifacts",
        "bad_config",
        "blob",
        "unknown",
        "blob_name",
        "build",
        "channel",
        "clock",
        "commit",
        "json",
        "name",
        "not_configured",
        "release_id",
        "sha256",
        "shape",
        "size",
        "storage_unreachable",
        "unavailable",
        "version",
    }
)


def _update_reason(exc: BaseException) -> str:
    """Short reason code. Never an exception message, URL, or SAS."""

    reason = exc.args[0] if exc.args else "unavailable"
    if isinstance(reason, str) and reason in _UPDATE_REASONS:
        return reason
    return "unavailable"

from spanopticon_models.payment import (
    MIN_STABLECOIN_CHARGE_CENTS,
    MAX_STABLECOIN_CHARGE_CENTS,
)

_CHARGE_RANGE = f"${MIN_STABLECOIN_CHARGE_CENTS / 100:,.2f}–${MAX_STABLECOIN_CHARGE_CENTS / 100:,.2f} USD"
_CHECKOUT_DETAIL = {
    "charge_total_too_low": f"Lease total is below the ${MIN_STABLECOIN_CHARGE_CENTS / 100:,.2f} minimum; allowed range is {_CHARGE_RANGE}",
    "charge_total_too_high": f"Lease total exceeds the ${MAX_STABLECOIN_CHARGE_CENTS / 100:,.2f} maximum; allowed range is {_CHARGE_RANGE}",
    CODE_LEASE_CREATE_FAILED: "lease create failed",
}


def _lease_json(
    status_code: int,
    code: str,
    detail: str,
    *,
    error: str | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Typed lease failure. ``error`` is an exception class name, never a message."""

    body: dict[str, str] = {"detail": detail, "code": code}
    if error:
        body["error"] = error
    return JSONResponse(status_code=status_code, content=body, headers=headers)


def _agent_updates(request: Request):
    runtime = getattr(request.app.state, "agent_updates", None)
    if runtime is None:
        from hypermesh_service.updates.source import resolve_agent_updates

        runtime = resolve_agent_updates()
        request.app.state.agent_updates = runtime
    return runtime


def _store(request: Request) -> HypermeshStore:
    store = getattr(request.app.state, "hm_store", None)
    if store is None:
        store = new_seeded_store()
        request.app.state.hm_store = store
    cache = getattr(request.app.state, "hm_read_cache", None)
    if cache is not None and store.read_cache is None:
        store.read_cache = cache
    return store


def _read_cache(request: Request) -> InProcessTtlCache:
    cache = getattr(request.app.state, "hm_read_cache", None)
    if cache is None:
        cache = InProcessTtlCache(
            ttl_s=resolve_read_cache_ttl_s(os.environ.get("HYPERMESH_READ_CACHE_TTL_S")),
            max_entries=resolve_read_cache_max_entries(
                os.environ.get("HYPERMESH_READ_CACHE_MAX_ENTRIES")
            ),
        )
        request.app.state.hm_read_cache = cache
    store = getattr(request.app.state, "hm_store", None)
    if store is not None and store.read_cache is None:
        store.read_cache = cache
    return cache


async def _refuse_banned_device(tenant_id: uuid.UUID, device_id: uuid.UUID) -> None:
    from hypermesh_service.identity_authority import route_subject_banned

    if await route_subject_banned(tenant_id, "device", device_id):
        raise HTTPException(status_code=403, detail="device is banned")


async def _refuse_banned_user(tenant_id: uuid.UUID, user_id: uuid.UUID) -> None:
    from hypermesh_service.identity_authority import route_subject_banned

    if await route_subject_banned(tenant_id, "user", user_id):
        raise HTTPException(status_code=403, detail="user is banned")


def _payment(request: Request) -> PaymentClient:
    client = getattr(request.app.state, "payment_client", None)
    if client is None:
        raise HTTPException(503, "Payment owner is not configured")
    return client


def _contract(request: Request) -> ContractClient:
    client = getattr(request.app.state, "contract_client", None)
    if client is None:
        client = resolve_contract_client()
        request.app.state.contract_client = client
    return client


def _self_use_contract(request: Request) -> ContractClient:
    from hypermesh_service.self_use_contract import configured_authority
    # Explicit local authority configuration applies only to verified self-use.
    # Existing private deployments and injected tests retain their owner client.
    return configured_authority() or _contract(request)


def _program(request: Request):
    from hypermesh_service.program_client import LocalProgramClient

    client = getattr(request.app.state, "program_client", None)
    if client is None:
        client = LocalProgramClient()
        request.app.state.program_client = client
    return client


def _class_or_404(store: HypermeshStore, tenant_id: uuid.UUID, class_id: str) -> HardwareClass:
    hw = store.classes_for(tenant_id).get(class_id)
    if hw is None:
        raise HTTPException(status_code=404, detail="Hardware class not found")
    return hw


def _device_or_404(store: HypermeshStore, tenant_id: uuid.UUID, device_id: uuid.UUID) -> Device:
    device = store.devices_for(tenant_id).get(device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found")
    return device


def _lease_or_404(store: HypermeshStore, tenant_id: uuid.UUID, lease_id: uuid.UUID) -> Lease:
    lease = store.leases_for(tenant_id).get(lease_id)
    if lease is None:
        raise HTTPException(status_code=404, detail="Lease not found")
    return lease


def _bearer_secret(request: Request) -> str | None:
    raw = request.headers.get("Authorization")
    if not raw:
        return None
    scheme, _, token = raw.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


async def _require_device_auth(
    request: Request,
    store: HypermeshStore,
    claimed_device_id: uuid.UUID | None,
    *,
    allow_recertification: bool = False,
) -> Device:
    tenant_id = require_tenant_id(request)
    secret = _bearer_secret(request)
    if secret is None:
        raise HTTPException(status_code=401, detail="Device credential required")
    from hypermesh_service.persist import MemoryPersistSession
    from hypermesh_service.machine_identity import runtime_identity
    device_id = None
    if secret.startswith("hm_msi_") or not isinstance(store._persist, MemoryPersistSession):
        device_id = await runtime_identity(request, secret, claimed_device_id,
            allow_recertification=allow_recertification)
    device = store.devices_for(tenant_id).get(device_id) if device_id else store.device_by_secret(tenant_id, secret)
    if device is None:
        raise HTTPException(status_code=401, detail="Invalid device credential")
    if claimed_device_id is not None and device.id != claimed_device_id:
        raise HTTPException(status_code=403, detail="Device credential does not match device_id")
    return device


def _require_site_machine_token(request: Request) -> SiteMachinePrincipal:
    return require_site_machine_token(request, _store(request))


def _require_gateway_auth(request: Request, store: HypermeshStore) -> GatewayRecord:
    tenant_id = require_tenant_id(request)
    secret = _bearer_secret(request)
    if secret is None:
        raise HTTPException(status_code=401, detail="Gateway service credential required")
    record = store.gateway_by_secret(tenant_id, secret)
    if record is None:
        raise HTTPException(status_code=401, detail="Invalid gateway service credential")
    return record


def _ticket_row(
    issued: IssuedTicket,
    path_b_state: PathBState,
    *,
    catalog_id: str | None = None,
    catalog_origin=None,
    catalog_admitted: bool = False,
    activated_at: datetime | None = None,
    renter_organization_id: uuid.UUID | None = None,
    digest_meters: list[str] | None = None,
) -> GatewayTicketRow:
    return GatewayTicketRow(
        digest_meters=digest_meters or [],
        lease_id=issued.lease_id,
        device_id=issued.device_id,
        assigned_gateway_id=issued.assigned_gateway_id,
        client_address=issued.client_address,
        status=issued.status,
        exp=issued.exp,
        ticket=issued.ticket,
        path_b_state=path_b_state,
        purpose=issued.purpose,
        catalog_id=catalog_id,
        catalog_origin=catalog_origin,
        catalog_admitted=catalog_admitted,
        activated_at=activated_at,
        renter_organization_id=renter_organization_id,
    )


def _public_class_ids(store: HypermeshStore, tenant_id: uuid.UUID) -> set[str]:
    return {row.id for row in store.classes_for(tenant_id).values() if row.public_sku}


async def _human_host_owner(request, store, device_id):
    from hypermesh_service.device_access import caller_host_org, require_device_owner

    tenant, writer, device = await require_device_owner(request, store, device_id)
    if not writer.human:
        raise HTTPException(403, "A human tenant session is required")
    if await caller_host_org(request, tenant, writer) != device.host_org_id:
        raise HTTPException(403, "Host organization membership required")
    return tenant, device


async def _host_privacy(request, device_id, private=None):
    store = _store(request)
    tenant, device = await _human_host_owner(request, store, device_id)
    value = store._persist.host_privacy(tenant, device_id, device.host_org_id, private)
    if value is None:
        raise HTTPException(404, "Device not found")
    return {"private": value}


@router.get("/devices/{device_id}/private")
async def host_privacy(request: Request, device_id: uuid.UUID) -> dict[str, bool]:
    return await _host_privacy(request, device_id)


@router.put("/devices/{device_id}/private/{private}")
async def set_host_privacy(request: Request, device_id: uuid.UUID, private: bool) -> dict[str, bool]:
    return await _host_privacy(request, device_id, private)


@router.put("/devices/{device_id}/selling-holds/{authority}/{held}")
async def set_selling_hold(request: Request, device_id: uuid.UUID,
                           authority: Literal["leaser", "admin"], held: bool) -> dict:
    from hypermesh_service.operator_auth import require_resolve_actor

    store = _store(request)
    if authority == "admin":
        tenant = require_resolve_actor(request, human_only=True)
    else:
        tenant, _ = await _human_host_owner(request, store, device_id)
    result = store._persist.set_selling_hold(tenant, device_id, authority, held)
    if result is None:
        raise HTTPException(404, "Device not found")
    return result


@router.get(
    "/ready",
    summary="Hypermesh process is listening",
    description=(
        "Cheap liveness for the deployed image. No key and no catalog read. "
        "The response carries x-hypermesh-revision. HTTP 200 means the process "
        "is listening. When AIUDITOR_SERVICE_URL is set and "
        "AIUDITOR_INTERNAL_TOKEN is empty, the body adds "
        "contract_client=aiuditor_token_unset. Checkout, lease, and chat "
        "stay authenticated. Served by hypermesh-service via the gateway edge proxy."
    ),
    openapi_extra={"security": []},
)
async def hypermesh_ready(request: Request) -> dict[str, str]:
    body = {"status": "ok"}
    flag = misconfigured_contract_code(_contract(request))
    if flag is not None:
        body["contract_client"] = flag
    return body


@router.get(
    "/classes",
    response_model=list[HardwareClass],
    summary="List public Hypermesh classes",
    description=(
        "Public Hypermesh / Hyperme.sh hardware classes. No key required. "
        "Returns public_sku=true only. Thor is not listed. Tennessee Windage "
        "is a different product and is not on this path. Checkout, lease, and "
        "chat stay authenticated."
    ),
    openapi_extra={"security": []},
)
async def list_classes(request: Request) -> list[HardwareClass]:
    tenant_id = browse_tenant_id(request)

    def load() -> list[HardwareClass]:
        return [row for row in _store(request).classes_for(tenant_id).values() if row.public_sku]

    return read_through(_read_cache(request), cache_key("classes", tenant_id), load)


@router.get(
    "/nodes",
    response_model=list[PublicNode],
    summary="List public Hypermesh nodes",
    description=(
        "Public Hypermesh / Hyperme.sh boxes that have checked in. No key. "
        "A seeded device with no heartbeat is not listed. Returns public_sku "
        "classes only. Public label is class_id plus the first eight of the "
        "device id. No serial, org, keys, or device_id. "
        "selling is true only when the box is selling. Not GET /devices and "
        "not the renter chooser. Checkout, lease, and chat stay authenticated."
    ),
    openapi_extra={"security": []},
)
async def list_public_nodes_route(request: Request) -> list[PublicNode]:
    tenant_id = browse_tenant_id(request)

    def load() -> list[PublicNode]:
        return list_public_nodes(_store(request), tenant_id)

    return read_through(_read_cache(request), cache_key("nodes", tenant_id), load)


@router.get(
    "/catalog",
    response_model=list[CatalogStatus],
    summary="List public Hypermesh catalog",
    description=(
        "Public Hypermesh / Hyperme.sh Full Model catalog. No key required. "
        "Returns marketplace rows whose hardware class has public_sku=true. "
        "No restricted offerings, host credentials, or tickets. Checkout, lease, and "
        "chat stay authenticated."
    ),
    openapi_extra={"security": []},
)
async def list_catalog(request: Request) -> list[CatalogStatus]:
    tenant_id = browse_tenant_id(request)

    def load() -> list[CatalogStatus]:
        store = _store(request)
        store.reload_host_eligibility(tenant_id, tables=("classes", "catalog", "jobs"))
        public_ids = _public_class_ids(store, tenant_id)
        from hypermesh_service.catalog_pack import benchable
        if not any(row.class_id in public_ids and benchable(row)
                   for row in store.catalog_for(tenant_id).values()):
            raise HTTPException(503, "catalog not benchable")
        pending = pending_soak_catalog_ids(store, tenant_id)
        return [
            CatalogStatus(**row.model_dump(), certification_state=catalog_certification_state(row, pending))
            for row in store.catalog_for(tenant_id).values()
            if row.class_id in public_ids
            and visible_catalog_row(row)
        ]

    return read_through(_read_cache(request), cache_key("catalog", tenant_id), load)


@router.get("/scorecards", response_model=list[ScorecardRecord])
async def list_scorecards(request: Request) -> list[ScorecardRecord]:
    tenant_id = require_tenant_id(request)
    store = _store(request)
    store.reload_host_eligibility(tenant_id, tables=("scorecards",))
    from hypermesh_service.recertification import scorecard_fresh
    devices = store.devices_for(tenant_id)
    return [row.model_copy(update={"certification_fresh": scorecard_fresh(devices.get(row.device_id), row)})
            for row in store.scorecards_for(tenant_id).values()]


@router.get("/payouts")
async def list_payouts(request: Request) -> list[dict[str, object]]:
    """Host-owed rows for a green window. Not a chain send."""

    from hypermesh_service.payment_obligations import read_obligations

    if request_has_internal_token(request, settings.hypermesh_internal_token):
        return await read_obligations(require_tenant_id(request))
    tenant_id, writer = await require_device_writer(request)
    org_id = await caller_host_org(request, tenant_id, writer)
    if org_id is None:
        raise HTTPException(403, "Host organization required")
    store = _store(request)
    store.reload_host_eligibility(tenant_id, tables=("leases",))
    owned = {str(lease.id) for lease in store.leases_for(tenant_id).values()
             if lease.host_org_id == org_id}
    if not owned:
        return []
    return [
        {key: row[key] for key in ("lease_id", "status", "host_paid", "net_cents", "net_usdc_atoms") if key in row}
        for row in await read_obligations(tenant_id)
        if str(row.get("lease_id")) in owned
    ]


@router.get(
    "/ops/fleet-health",
    response_model=FleetHealthReport,
    summary="List device health and open or recent fleet alerts",
    description=(
        "Network admin (operator:console or operator:support, or a "
        "purpose=service exchange) sees the tenant fleet. A host operator "
        "sees devices for the host_org_id on the tenant session. Renters "
        "are refused. Health rows are not writable here. Each device includes "
        "held_pull_count and held_pull_reason when the disk gate is holding "
        "a lab_pull."
    ),
)
async def list_fleet_health(request: Request) -> FleetHealthReport:
    access = require_fleet_health_reader(request)
    tenant_id = require_tenant_id(request)
    return fleet_health_report(_store(request), tenant_id, access)


@router.post(
    "/internal/fleet-health/expected-build",
    response_model=FleetHealthConfig,
    include_in_schema=False,
)
async def set_fleet_expected_build(
    request: Request, body: ExpectedBuildCommitUpdate
) -> FleetHealthConfig:
    """Deploy path. Internal token only. Does not write device health."""

    require_internal_settle(request)
    tenant_id = require_tenant_id(request)
    return set_expected_build_commit(
        _store(request), tenant_id, body.expected_build_commit
    )


def _portal_host_status(store: HypermeshStore, tenant_id: uuid.UUID, devices: list[Device]) -> list[HostStatus]:
    refresh_fleet_reads(store, tenant_id)
    catalog_ids = certified_catalog_ids_by_device(store, tenant_id)
    return [
        attach_host_health(
            store,
            row,
            row.to_host_status(
                store.tunnel_for_device(tenant_id, row.id),
                store=store,
                certified_catalog_ids=catalog_ids.get(row.id, []),
            ),
        )
        for row in devices
    ]


@router.get("/devices", response_model=list[Device] | list[HostStatus])
async def list_devices(
    request: Request, view: str | None = None, lab: bool | None = None
) -> list[Device] | list[HostStatus]:
    tenant_id, reader = await require_device_writer(request)
    store = _store(request)
    devices = [
        row for row in store.devices_for(tenant_id).values()
        if row.archived_at is None and (reader.fleet_wide or reader.host_org_id == row.host_org_id)
    ]
    if lab is not None:
        devices = [row for row in devices if row.lab is lab]
    if view == "portal":
        return _portal_host_status(store, tenant_id, devices)
    return devices


@router.get(
    "/host-org",
    response_model=CallerHostOrg,
    summary="The caller's own host organization",
    description=(
        "Host organization from the caller's membership, used to register "
        "boxes and to show which hosts the caller may manage. fleet_wide is "
        "true for host support, purpose=service and the internal token."
    ),
)
async def get_caller_host_org(request: Request) -> CallerHostOrg:
    tenant_id, writer = await require_device_writer(request)
    return CallerHostOrg(
        host_org_id=await caller_host_org(request, tenant_id, writer),
        fleet_wide=writer.fleet_wide,
    )


@router.get("/host-org/devices", response_model=list[HostStatus])
async def host_org_devices(request: Request) -> list[HostStatus]:
    tenant_id, writer = await require_device_writer(request)
    organization = await caller_host_org(request, tenant_id, writer)
    if organization is None:
        return []
    store = _store(request)
    devices = [d for d in store.devices_for(tenant_id).values()
               if d.host_org_id == organization and d.archived_at is None]
    return _portal_host_status(store, tenant_id, devices)


@router.get("/host-org/workloads", response_model=list[HostWorkload])
async def host_workloads(request: Request) -> list[HostWorkload]:
    tenant_id, writer = await require_device_writer(request)
    organization = await caller_host_org(request, tenant_id, writer)
    if organization is None:
        return []
    store = _store(request)
    store.reload_host_eligibility(tenant_id, tables=("leases",))
    rows = {
        device.id: HostWorkload(device_id=device.id, host_name=device.host_name or device.class_id)
        for device in store.devices_for(tenant_id).values()
        if device.host_org_id == organization and device.enrolled and device.archived_at is None
    }
    for lease in store.leases_for(tenant_id).values():
        row = rows.get(lease.device_id)
        if row is None or lease.host_org_id != organization:
            continue
        if lease.status == LeaseStatus.ACTIVE:
            row.running += 1
        elif lease.status in (LeaseStatus.PAID, LeaseStatus.STARTING):
            row.awaiting_start += 1
    return sorted(rows.values(), key=lambda row: (row.host_name.casefold(), row.device_id))


@router.get("/host-org/classes", response_model=list[HardwareClass])
async def list_enrollment_classes(request: Request) -> list[HardwareClass]:
    """Authenticated registration choices; experimental rows never enter public browse."""
    tenant_id, _ = await require_device_writer(request)
    return [row for row in _store(request).classes_for(tenant_id).values()
            if row.public_sku or (
                experimental_enrollment_enabled() and row.id == DARWIN_LAB_CLASS_ID
            ) or (halo_vulkan_test_enabled() and row.id == HALO_VULKAN_CLASS_ID)]


@router.post(
    "/devices",
    response_model=DeviceCreated,
    status_code=status.HTTP_201_CREATED,
    description=(
        "Host organization session, host support, purpose=service or the "
        "internal token. host_org_id defaults to the caller's own host "
        "organization; naming another organization gets 403. A site_id "
        "follows the PATCH /devices/{id} rules: the host organization must "
        "own the site (403), a site without an owner is 409, and a new "
        "site_id is created owned by the host organization."
    ),
)
async def create_device(request: Request, body: DeviceCreate) -> DeviceCreated:
    tenant_id, writer = await require_device_writer(request)
    validate_managed_serial(body.serial, body.role)
    require_experimental_admission(body.class_id)
    if body.class_id == HALO_VULKAN_CLASS_ID:
        raise HTTPException(409, "Halo Vulkan fixtures require native paused host registration")
    host_org_id = body.host_org_id or await caller_host_org(request, tenant_id, writer)
    if host_org_id is None:
        raise HTTPException(
            status_code=422,
            detail="host_org_id is required when the caller has no host organization",
        )
    writer.require(host_org_id)
    if body.serial.startswith(MANAGED_FLEET_SERIAL):
        require_managed_scope(tenant_id, host_org_id, body.serial, body.class_id)
    store = _store(request)
    _class_or_404(store, tenant_id, body.class_id)
    if store.serial_taken(tenant_id, body.serial):
        raise HTTPException(status_code=409, detail="Device serial already registered")
    raw = new_enroll_token()
    device = Device(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        class_id=body.class_id,
        host_org_id=host_org_id,
        serial=body.serial,
        path_a=(body.path_a.model_copy(update={"intake_result": "pending"})
                if body.class_id == DARWIN_LAB_CLASS_ID or body.serial.startswith(MANAGED_FLEET_SERIAL) else body.path_a),
        sell_state=SellState.NA,
        enroll_token_hash=hash_enroll_token(raw),
        enroll_token_prefix=token_prefix(raw),
        usdc_pubkey=body.usdc_pubkey,
        site_id=body.site_id,
        role=body.role,
        lab=body.lab,
        created_at=datetime.now(UTC),
    )
    if device.site_id is None:
        store.devices_for(tenant_id)[device.id] = device
    else:
        site = ensure_site(store, tenant_id, device.site_id, creator_org=host_org_id)
        require_bindable(site, device)
        # Store the device unbound, then bind it the same way as PATCH: under
        # a share lock on the site row and only while its organization owns
        # the site. If the owner changed after the check above, the new
        # device is removed.
        store.devices_for(tenant_id)[device.id] = device.model_copy(update={"site_id": None})
        if not store.bind_device_site_if_owner(
            tenant_id, device.id, device.site_id, host_org_id
        ):
            store.devices_for(tenant_id).pop(device.id)
            raise HTTPException(status_code=409, detail=SITE_OWNER_CHANGED)
    return DeviceCreated(**device.model_dump(), issued_enroll_token=raw)


def _readable_device(store, tenant_id, reader, device_id) -> Device:
    device = _device_or_404(store, tenant_id, device_id)
    if not reader.fleet_wide and reader.host_org_id != device.host_org_id:
        raise HTTPException(status_code=404, detail="Device not found")
    return device


@router.get("/devices/{device_id}", response_model=Device)
async def get_device(request: Request, device_id: uuid.UUID) -> Device:
    tenant_id, reader = await require_device_writer(request)
    return _readable_device(_store(request), tenant_id, reader, device_id)


@router.get("/devices/{id}/path-b/runs", response_model=PathBDeviceRuns, deprecated=True,
            summary="List Host certification runs (legacy route)")
@router.get(
    "/devices/{id}/certification/runs",
    response_model=PathBDeviceRuns,
    summary="List Host certification runs",
)
async def list_device_path_b_runs(request: Request, id: uuid.UUID) -> PathBDeviceRuns:
    tenant_id, reader = await require_device_writer(request)
    store = _store(request)
    device = _readable_device(store, tenant_id, reader, id)
    return path_b_device_runs(device, store.path_b_jobs_for_device(tenant_id, device.id))


@router.get("/path-b/runs/{run_id}", response_model=PathBRun, deprecated=True,
            summary="Read a Host certification run (legacy route)")
@router.get(
    "/certification/runs/{run_id}",
    response_model=PathBRun,
    summary="Read a Host certification run",
)
async def get_path_b_run(request: Request, run_id: uuid.UUID) -> PathBRun:
    tenant_id, reader = await require_device_writer(request)
    store = _store(request)
    job = store.path_b_job_by_id(tenant_id, run_id)
    device = store.devices_for(tenant_id).get(job.device_id) if job else None
    if device is None or (not reader.fleet_wide and device.host_org_id != reader.host_org_id):
        raise HTTPException(status_code=404, detail="Certification run not found")
    return path_b_run_from_job(job, device)


@router.patch(
    "/devices/{device_id}",
    response_model=Device,
    summary="Bind a box to a site_id",
    description=(
        "Host owner or host support (operator:support). Another organization "
        "gets 403. The device's organization must own the site (403 "
        "otherwise; 409 when the site has no owner). A new site_id is created "
        "owned by the device's organization. Device.site_id is the Brewnix "
        "enqueue scope (token site_id). Empty site_id unbinds."
    ),
)
async def bind_device_site(
    request: Request, device_id: uuid.UUID, body: DeviceSiteBind
) -> Device:
    store = _store(request)
    tenant_id, _, device = await require_device_owner(request, store, device_id)
    if body.site_id is None:
        updated = device.model_copy(update={"site_id": None})
        store.devices_for(tenant_id)[device.id] = updated
        return updated
    site = ensure_site(store, tenant_id, body.site_id, creator_org=device.host_org_id)
    require_bindable(site, device)
    # The update is conditional on the site row, which it holds a share lock
    # on: an owner change that lands after the check above makes it store
    # nothing, so there is no write to undo.
    if not store.bind_device_site_if_owner(
        tenant_id, device.id, body.site_id, device.host_org_id
    ):
        raise HTTPException(status_code=409, detail=SITE_OWNER_CHANGED)
    updated = store.devices_for(tenant_id).get(device.id)
    if updated is None:
        raise HTTPException(status_code=404, detail="Device not found")
    return updated


@router.post("/agent/test-lab-maintenance")
async def maintenance_request(request: Request, body: lab_controller.MaintenanceRequest):
    import time
    from starlette.concurrency import run_in_threadpool
    from starlette.responses import JSONResponse
    from fastapi.encoders import jsonable_encoder

    tenant = require_enroll_tenant(request)
    lab_controller.authorize(body, tenant, time.time())
    await lab_controller.check_authority(
        tenant, body.device_id, maintenance_release=body.action == "release")
    store = _store(request)
    result = await run_in_threadpool(lab_controller.handle, store._persist, body, store.shared_capacity)
    return JSONResponse(jsonable_encoder(result), headers={"Cache-Control": "no-store"})


@router.post("/agent/test-lab-controller")
async def controller_request(request: Request, body: lab_controller.LabRequest):
    import time
    from starlette.concurrency import run_in_threadpool
    from starlette.responses import JSONResponse
    from fastapi.encoders import jsonable_encoder

    tenant = require_enroll_tenant(request)
    lab_controller.authorize(body, tenant, time.time())
    await lab_controller.check_authority(tenant, body.device_id)
    result = await run_in_threadpool(lab_controller.handle, _store(request)._persist, body)
    return JSONResponse(jsonable_encoder(result), headers={"Cache-Control": "no-store"})


@router.post("/devices/{device_id}/enroll-token", response_model=EnrollTokenResponse)
async def issue_enroll_token(
    request: Request,
    device_id: uuid.UUID,
    body: EnrollTokenRequest | None = None,
) -> EnrollTokenResponse:
    tenant_id, writer = await require_device_writer(request)
    await _refuse_banned_device(tenant_id, device_id)
    store = _store(request)
    device = _device_or_404(store, tenant_id, device_id)
    # An enroll token can replace the owner's same-name host, so only the
    # owner (or host support) may issue one.
    writer.require(device.host_org_id)
    if device.serial.startswith(MANAGED_FLEET_SERIAL):
        from starlette.concurrency import run_in_threadpool

        if body is not None and body.role is not None and body.role is not PlaneRole.HOST:
            raise HTTPException(422, "Managed fleet requires a model host")
        session_factory = getattr(store._persist, "session_factory", None)
        if session_factory is None:
            raise HTTPException(503, "Managed fleet enrollment requires persistent storage")
        token = await run_in_threadpool(remint_pending_token, session_factory, tenant_id, device_id, device.host_org_id)
        return EnrollTokenResponse(enroll_token=token, role=PlaneRole.HOST)
    require_experimental_admission(device.class_id)
    if device.archived_at is not None:
        raise HTTPException(status_code=410, detail="Host archived; register a new box for fresh credentials")
    raw = new_enroll_token()
    pinned = (
        body.role
        if body is not None and body.role is not None
        else device.role
    )
    store.devices_for(tenant_id)[device.id] = device.model_copy(
        update={
            "enroll_token_hash": hash_enroll_token(raw),
            "enroll_token_prefix": token_prefix(raw),
            "role": pinned,
        }
    )
    return EnrollTokenResponse(enroll_token=raw, role=pinned)


@router.post(
    "/devices/{device_id}/deenroll",
    response_model=Device,
    summary="Retire a host: drop the device credential and the host peer",
    description=(
        "Host owner or host support (operator:support). "
        "Another organization's session gets 403. Fails live leases "
        "(ticket + lease_stop), revokes "
        "the standing WG peer, and clears the device secret. Lease expiry "
        "does not do this. The identity is permanently archived. Register "
        "a new box for fresh credentials. Idempotent."
    ),
)
async def deenroll_device_route(request: Request, device_id: uuid.UUID) -> Device:
    tenant_id, writer = await require_device_writer(request)
    device = _device_or_404(_store(request), tenant_id, device_id)
    writer.require(device.host_org_id)
    result = getattr(request.app.state, "database_guard", None)
    if result is not None and result.blocked:
        # The middleware permits this exact authenticated route for retrying a
        # committed retirement, never for retiring another host while blocked.
        if (device.enrolled or device.archived_at is None or device.device_secret_hash is not None
                or result.enrolled_hosts != 0 or result.high_water <= 0
                or "database looks wiped" not in (result.reason or "")):
            raise HTTPException(status_code=503, detail="Database guard blocks host retirement")
        from hypermesh_service.enrollment_guard import MarkerUpdateFailed, repair_after_deenrollment
        from hypermesh_service.machine_identity import revoke_retired_host

        # A previous retirement may have committed after only partial authority
        # revocation. Keep returning 503 until every authority confirms the retry.
        await revoke_retired_host(tenant_id, device_id)
        try:
            repair_after_deenrollment(_store(request), tenant_id)
        except MarkerUpdateFailed:
            raise HTTPException(status_code=503, detail="Enrollment marker could not be repaired; retry") from None
        return device
    return await deenroll_device(
        _store(request),
        tenant_id,
        device_id,
        payment=_payment(request),
        actor=writer.audit_actor,
    )


@router.get(
    "/renter/hosts",
    response_model=list[RenterHost],
    summary="List hosts a renter may choose",
    description=(
        "Same credentials as POST /leases. Optional catalog_id lists a "
        "selling host that can fit that model, including one with nothing "
        "loaded. A host already loaded green for the model is listed first. "
        "Omit catalog_id for the same selling posture with no model bind. "
        "Host role only. Public label is class_id plus the first eight of "
        "device_id. certified_catalog_ids lists catalog rows this host is "
        "certified to run. Not GET /devices and not the host console."
    ),
)
async def list_renter_hosts(
    request: Request, catalog_id: str | None = None,
    protection_requirements: list[ProtectionMode] = Query(default=[]),
) -> list[RenterHost]:
    tenant_id = require_tenant_id(request)
    if len(protection_requirements) != len(set(protection_requirements)):
        raise HTTPException(status_code=422, detail="duplicate protection requirement")
    # An empty qualified set is explicit until the independently approved,
    # boot-bound registry and lease-start verifier exist. Do not use read cache
    # entries for ordinary hosts to answer a protection-filtered request.
    if protection_requirements:
        return []
    chosen = (catalog_id or "").strip()

    def load() -> list[RenterHost]:
        store = _store(request)
        catalog_ids = certified_catalog_ids_by_device(store, tenant_id)
        return [
            to_renter_host(device, catalog_ids.get(device.id, []))
            for device in list_renter_host_devices(store, tenant_id, chosen or None)
        ]

    return read_through(
        _read_cache(request),
        cache_key("hosts", tenant_id, chosen),
        load,
    )


@router.get(
    "/renter/catalog",
    response_model=list[RenterCatalogEntry],
    summary="List the renter catalog with certified hosts",
    description=(
        "Same rows as the public catalog, for a signed-in renter. "
        "certified_hosts is device id and public label only. The public "
        "catalog does not include device ids. No serial and no measured rates. "
        "Checkout stays on the existing lease route."
    ),
)
async def list_renter_catalog_route(request: Request) -> list[RenterCatalogEntry]:
    tenant_id = require_tenant_id(request)
    return list_renter_catalog(_store(request), tenant_id)


@router.get("/leases", response_model=list[Lease])
async def list_leases(request: Request) -> list[Lease]:
    refuse_machine_renter_identity(request)
    tenant_id = require_tenant_id(request)
    reader = await lease_reader_id(request, tenant_id)
    store = _store(request)
    store.reload_host_eligibility(tenant_id, tables=("leases",))
    return [lease for lease in store.leases_for(tenant_id).values()
            if reader is None or lease.renter_user_id == reader]


@router.get(
    "/renter/host-tickets",
    response_model=HostTicketPresenceList,
    summary="Which host leases already have a gateway ticket",
    description=(
        "Same tenant credential as GET /leases. One row per issued ticket "
        "that is not revoked. ticket_present is the only grant fact. The "
        "signed blob and the host address stay on GET /gateway/tickets."
    ),
)
async def list_renter_host_tickets(request: Request) -> HostTicketPresenceList:
    tenant_id = require_tenant_id(request)
    store = _store(request)
    return HostTicketPresenceList(
        hosts=present_host_tickets(
            store.tickets_for(tenant_id).values(),
            store.revoked_tickets_for(tenant_id),
        )
    )


from hypermesh_service.lease_checkout import LeaseCheckout, present_checkout


@router.post(
    "/leases",
    response_model=LeaseCheckout,
    status_code=status.HTTP_201_CREATED,
    summary="Create a pending renter lease with a USD card payment quote",
    description=(
        "Renter human / portal: tenant-session JWT after OIDC + PKCE + "
        "switch-tenant. Renter CLI: gateway exchange JWT from a "
        "purpose=renter API key (X-Api-Key + X-Tenant-ID at the gateway), "
        "scoped to that key's tenant. Automation: gateway exchange JWT from a "
        "purpose=service API key (X-Api-Key + X-Tenant-ID at the gateway). "
        "Authorization is verified (signature and tenant claims) before it "
        "is forwarded to payment provider. Not raw Keycloak. Not a pasted "
        "API key or chat/KV-stashed portal JWT. Raw Keycloak on the "
        "payment hop stays 403."
    ),
    openapi_extra={"security": [{"BearerAuth": []}]},
)
async def create_lease(request: Request, body: LeaseCreate) -> Lease:
    refuse_machine_renter_identity(request)
    from controlplane_api.metrics import (
        clear_host_selection,
        finish_host_selection,
        note_host_selection,
    )

    clear_host_selection()
    try:
        require_inbound_writer(request)
        tenant_id = require_tenant_id(request)
        if body.device_id is not None:
            await _refuse_banned_device(tenant_id, body.device_id)
        principal, renter_user_id = await current_billing_principal(
            request, tenant_id, body.renter_user_id
        )
        await _refuse_banned_user(tenant_id, renter_user_id)
        self_use_org = None
        if body.self_use:
            from hypermesh_service.self_use import verify_self_use
            self_use_org = await verify_self_use(request, tenant_id, body.device_id, _store(request))
        lease = await create_offered_lease(
            _store(request),
            _payment(request),
            tenant_id=tenant_id,
            body=body,
            authorization=principal.authorization,
            renter_user_id=renter_user_id,
            actor_subject=principal.sub,
            renter_organization_id=getattr(request.state,'billing_organization_id',None),
            contract=_self_use_contract(request) if body.self_use else _contract(request),
            verified_self_use_org=self_use_org,
        )
        async with checkout_capacity(_store(request), lease) as current:
            result = await present_checkout(current, _payment(request), principal.authorization)
        finish_host_selection(201)
        return result
    except HostUnavailableTransient as exc:
        note_host_selection("transient_503")
        finish_host_selection(exc.status_code)
        return _lease_json(
            exc.status_code,
            exc.code,
            exc.detail,
            headers={"Retry-After": str(exc.retry_after_s)},
        )
    except LeasePrecondition as exc:
        finish_host_selection(exc.status_code)
        return _lease_json(exc.status_code, exc.code, exc.detail)
    except HTTPException as exc:
        aiuditor_code = getattr(exc, "aiuditor_code", None)
        if isinstance(aiuditor_code, str) and aiuditor_code:
            finish_host_selection(exc.status_code)
            return _lease_json(exc.status_code, aiuditor_code, str(exc.detail))
        code = HOST_PRECONDITION_CODES.get(exc.detail) if isinstance(exc.detail, str) else None
        finish_host_selection(exc.status_code)
        if code is None:
            raise
        return _lease_json(exc.status_code, code, exc.detail)
    except payment_checkout_errors() as exc:
        finish_host_selection(exc.status_code)
        return _lease_json(
            exc.status_code,
            exc.code,
            _CHECKOUT_DETAIL.get(exc.code, "lease create failed"),
            error=exc.error,
        )
    except Exception as exc:
        logger.exception("hypermesh lease create failed")
        finish_host_selection(status.HTTP_503_SERVICE_UNAVAILABLE)
        return _lease_json(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            CODE_LEASE_CREATE_FAILED,
            "lease create failed",
            error=type(exc).__name__,
        )


@router.post(
    "/auditor-tickets",
    response_model=IssuedTicket,
    status_code=status.HTTP_201_CREATED,
    summary="Mint a purpose=ir ticket for AIuditor classify",
    description=(
        "AIuditor grant. Not a renter lease payment. "
        "Tenant-session JWT, purpose=ir or purpose=service exchange, or "
        "internal token. Refuses renter keys, machine prefixes, and a "
        "device that already has a live renter lease."
    ),
)
async def create_auditor_ticket(
    request: Request, body: AuditorTicketCreate
) -> IssuedTicket:
    require_inbound_writer(request)
    tenant_id = require_auditor_ticket_actor(request)
    return issue_auditor_ticket(
        _store(request),
        tenant_id,
        body.device_id,
        reserved_hours=body.reserved_hours,
        operator_user_id=operator_user_id(request),
    )


@router.get("/leases/{lease_id}", response_model=Lease)
async def get_lease(request: Request, lease_id: uuid.UUID) -> Lease:
    refuse_machine_renter_identity(request)
    tenant_id = require_tenant_id(request)
    reader = await lease_reader_id(request, tenant_id)
    lease = _store(request).lease_by_id(tenant_id, lease_id)
    if lease is None or (reader is not None and lease.renter_user_id != reader):
        raise HTTPException(status_code=404, detail="Lease not found")
    return lease


async def _current_lease_payment(request: Request, lease_id: uuid.UUID, *, create: bool):
    lease = await get_lease(request, lease_id)
    principal, renter = await current_billing_principal(request, lease.tenant_id, lease.renter_user_id)
    if lease.renter_organization_id is not None and lease.renter_organization_id != getattr(request.state, "billing_organization_id", None):
        raise HTTPException(404, "Lease not found")
    if create:
        await _refuse_banned_user(lease.tenant_id, renter)
    try:
        if create:
            async with checkout_capacity(_store(request), lease) as current:
                return await present_checkout(current, _payment(request), principal.authorization)
        return await present_checkout(lease, _payment(request), principal.authorization, create=create)
    except payment_checkout_errors() as exc:
        raise HTTPException(exc.status_code, exc.code) from None


@router.get("/leases/{lease_id}/payment", response_model=LeaseCheckout)
async def get_lease_payment(request: Request, lease_id: uuid.UUID):
    """Read the current owner's payment projection."""
    return await _current_lease_payment(request, lease_id, create=False)


@router.post("/leases/{lease_id}/checkout", response_model=LeaseCheckout)
async def resume_lease_checkout(request: Request, lease_id: uuid.UUID):
    """Read the stored lease payment after rechecking admission."""
    require_inbound_writer(request)
    return await _current_lease_payment(request, lease_id, create=True)


@router.get("/leases/{lease_id}/receipt-provenance")
async def lease_receipt_provenance(request: Request, lease_id: uuid.UUID):
    lease = await get_lease(request, lease_id)
    return {"lease_id": str(lease.id), "self_use": lease.self_use,
            "billing_record_id": str(lease.billing_record_id) if lease.billing_record_id else None,
            "ruleset_version": lease.ruleset_version,
            "throughput_map_version": lease.throughput_map_version}


@router.get("/leases/{lease_id}/audit")
async def get_lease_audit(request: Request, lease_id: uuid.UUID) -> dict[str, list[dict[str, str]]]:
    """Customer export of offered→paid→active→ended/failed/refunded. No prompt body."""

    tenant_id = require_tenant_id(request)
    await get_lease(request, lease_id)
    return {"events": export_lease_audit(_store(request), tenant_id, lease_id)}


@router.post("/leases/{lease_id}/renew", response_model=Lease)
async def renew_lease_window(
    request: Request, lease_id: uuid.UUID, body: LeaseRenew
) -> Lease:
    """Extend reserved_hours and reissue the ticket. Does not stop the host job."""

    tenant_id = require_tenant_id(request)
    lease = _lease_or_404(_store(request), tenant_id, lease_id)
    await require_current_owner_or_internal(request,tenant_id=tenant_id,renter_user_id=lease.renter_user_id)
    if os.environ.get('USER_SCOPED_AUTHORITY_REQUIRED')=='1' and not request_has_internal_token(request,settings.hypermesh_internal_token):
        await current_billing_principal(request,tenant_id,lease.renter_user_id)
    _store(request).reload_host_eligibility(tenant_id, tables=("leases",))
    lease = _lease_or_404(_store(request), tenant_id, lease_id)
    if lease.private_model is not None:
        from hypermesh_service.private_models.renter import authorize_lease
        await authorize_lease(tenant_id, lease_id, require_download=False)
    return renew_lease(
        _store(request),
        tenant_id,
        lease_id,
        reserved_hours=body.reserved_hours,
    )


@router.post("/leases/{lease_id}/complete", response_model=Lease)
async def complete_lease(request: Request, lease_id: uuid.UUID) -> Lease:
    refuse_machine_renter_identity(request)
    tenant_id = require_tenant_id(request)
    lease = _lease_or_404(_store(request), tenant_id, lease_id)
    await require_current_owner_or_internal(request,tenant_id=tenant_id,renter_user_id=lease.renter_user_id)
    return await complete_green_window(
        _store(request), tenant_id, lease_id, payment=_payment(request)
    )


@router.post(
    "/leases/{lease_id}/close",
    response_model=Lease,
    summary="Withdraw an unpaid offer or close a lease as an operator",
    description=(
        "Renters may withdraw only offered, unpaid leases. Paid, starting, active "
        "and settled reservations require an internal token, an operator:resolve "
        "tenant session. Generic service keys do not authorize settlement. An operator close "
        "revokes the ticket, charges delivered minutes and refunds unused time, "
        "with the host owed for delivered time. Completed settlements are unchanged; "
        "an operator may reconcile an ended legacy window's undelivered time."
    ),
)
async def close_lease(request: Request, lease_id: uuid.UUID) -> Lease:
    tenant_id = require_tenant_id(request)
    lease = _lease_or_404(_store(request), tenant_id, lease_id)
    operator_close = await require_current_lease_close(
        request,tenant_id=tenant_id,
        renter_user_id=lease.renter_user_id,
        offered=(lease.status is LeaseStatus.OFFERED or (
            lease.accounting_backend is not None and lease.accounting_ref is None
            and lease.status is LeaseStatus.REFUNDED and lease.close_requested_at is not None
            and lease.ended_at is None)),
    )
    return await cancel_renter_lease(
        _store(request),
        tenant_id,
        lease_id,
        payment=_payment(request),
        offered_only=not operator_close,
    )


@router.put("/leases/{lease_id}/token-attempts/{attempt_id}")
async def reserve_attempt(request: Request, lease_id: uuid.UUID, attempt_id: uuid.UUID, body: TokenReservation):
    tenant = require_tenant_id(request)
    require_lease_create_principal(request, tenant)
    store = _store(request)
    lease = store.lease_by_id(tenant, lease_id)
    if lease is None:
        raise HTTPException(404, "Lease not found")
    await require_current_owner_or_internal(request, tenant_id=tenant, renter_user_id=lease.renter_user_id)
    if lease.kind != LeaseKind.P2_LOADED_MODEL or not lease.device_id:
        raise HTTPException(409, "A device-bound P2 lease is required")
    row = store._persist.record_token_attempt(tenant, lease_id, attempt_id, body.model_dump(exclude_none=True), final=False)
    if row is None:
        raise HTTPException(409, "Inactive lease or conflicting reservation")
    return accounting(row)


@router.put("/leases/{lease_id}/token-attempts/{attempt_id}/receipt")
async def reconcile_attempt(request: Request, lease_id: uuid.UUID, attempt_id: uuid.UUID, body: FinalUsage):
    tenant = require_tenant_id(request)
    store = _store(request)
    lease = store.lease_by_id(tenant, lease_id)
    if lease is None:
        raise HTTPException(404, "Lease not found")
    if lease.kind != LeaseKind.P2_LOADED_MODEL or not lease.device_id:
        raise HTTPException(409, "A device-bound P2 lease is required")
    await _require_device_auth(request, store, lease.device_id)
    row = store._persist.record_token_attempt(tenant, lease_id, attempt_id, body.model_dump(exclude_none=True), final=True)
    if row is None:
        raise HTTPException(409, "Missing reservation or conflicting receipt")
    return accounting(row)


from pydantic import BaseModel, ConfigDict, Field


class NamedMeterReading(BaseModel):
    model_config = ConfigDict(extra='forbid')
    meter: Literal['token_digest_count','prompt_digest_count']
    quantity: int = Field(strict=True, ge=0, le=2**63-1)
    batch_id: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}$')


class MeterBatchAdmission(BaseModel):
    model_config = ConfigDict(extra='forbid')
    batch_id: uuid.UUID
    meters: list[Literal['token_digest_count','prompt_digest_count']] = Field(min_length=1,max_length=2)


@router.post('/leases/{lease_id}/meter-admissions')
async def admit_meter_batch(request: Request, lease_id: uuid.UUID, body: MeterBatchAdmission):
    tenant=require_tenant_id(request)
    store=_store(request)
    gateway=_require_gateway_auth(request,store)
    if getattr(store,'meter_sender',None) is None:raise HTTPException(503,'Meter forwarding is not configured')
    from hypermesh_service.meter_readings import MeterReadingError
    from starlette.concurrency import run_in_threadpool
    try:
        result=await run_in_threadpool(store._persist.admit_meter_batch,tenant,lease_id,
            batch_id=body.batch_id,gateway_id=gateway.id,meters=body.meters)
    except MeterReadingError as exc:
        raise HTTPException(409,exc.code) from None
    if result is None:raise HTTPException(404,'Lease not found')
    return result


@router.post("/leases/{lease_id}/usage", response_model=Lease)
async def record_p2_usage(request: Request, lease_id: uuid.UUID, tokens: int = 0, loaded_hours: int = 0, reading: NamedMeterReading | None = None) -> Lease:
    tenant_id = require_tenant_id(request)
    store = _store(request)
    lease = _lease_or_404(store, tenant_id, lease_id)
    gateway_id=None
    if reading is None:
        await require_current_owner_or_internal(request,tenant_id=tenant_id,renter_user_id=lease.renter_user_id)
    elif not request_has_internal_token(request,settings.hypermesh_internal_token):
        gateway_id=_require_gateway_auth(request,store).id
    if lease.kind is not LeaseKind.P2_LOADED_MODEL:
        raise HTTPException(status_code=409, detail="Usage rows are P2 only")
    from hypermesh_service.meter_forwarding import enabled_lease
    if reading is not None:
        if tokens or loaded_hours:raise HTTPException(400,'Choose one usage format')
        if getattr(store,'meter_sender',None) is None:raise HTTPException(503,'Meter forwarding is not configured')
        from hypermesh_service.meter_readings import MeterReadingError
        from starlette.concurrency import run_in_threadpool
        try:
            result=await run_in_threadpool(store._persist.record_pending_meter,tenant_id,lease.id,gateway_id=gateway_id,**reading.model_dump())
        except MeterReadingError as exc:
            raise HTTPException(409,exc.code) from None
        if result is None:raise HTTPException(404,'Lease not found')
        return lease
    if enabled_lease(lease):raise HTTPException(409,'This lease requires named meter readings')
    if lease.status is not LeaseStatus.ACTIVE:
        raise HTTPException(status_code=409, detail="Lease is not active")
    if tokens < 0 or loaded_hours < 0:
        raise HTTPException(status_code=400, detail="Usage quantities must be >= 0")
    # Conditional increment of the usage columns only. A stale copy on this
    # replica must not write back status or any other column.
    usage = store.add_lease_usage(
        tenant_id, lease.id, tokens=tokens, loaded_hours=loaded_hours
    )
    if usage is None:
        raise HTTPException(status_code=409, detail="Lease is not active")
    return lease.model_copy(update={"usage": usage})


class ProviderFailureNotice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lease_id: uuid.UUID
    billing_record_id: uuid.UUID


@router.post("/internal/provider-failures", include_in_schema=False)
async def provider_failures(request: Request, body: ProviderFailureNotice):
    from hypermesh_service.lease_reconciliation import owner_payment, receive_provider_failures
    from hypermesh_service.lease_transactions import refresh_lease

    require_internal_settle(request)
    tenant = require_tenant_id(request)
    store = _store(request)
    lease = refresh_lease(store, tenant, body.lease_id)
    if lease is None:
        raise HTTPException(404, "Contract not found")
    if lease.billing_record_id != body.billing_record_id:
        raise HTTPException(409, "Contract payment binding differs")
    answer = await owner_payment(_payment(request), lease)
    if not answer or not answer.get("provider_failures"):
        raise HTTPException(409, "Provider has no committed failure report")
    receive_provider_failures(store, lease, answer)
    return {"lease_id": str(lease.id), "billing_record_id": str(body.billing_record_id),
            "received": sorted(set(answer["provider_failures"]))}


@router.post("/internal/payment-succeeded", response_model=None, include_in_schema=False)
async def ingest_payment_succeeded(request: Request) -> Lease | None:
    # Authenticated hook; normal payment notifications use the owner HTTP inbox
    # backed by Postgres, then reconcile through the payment owner API.

    from controlplane_events.payloads.payment_events import PaymentSucceededPayload

    require_internal_settle(request)
    tenant_id = require_tenant_id(request)
    body = await request.json()
    payload = PaymentSucceededPayload.model_validate(body)
    if payload.tenant_id != tenant_id:
        raise HTTPException(status_code=403, detail="tenant_id must match X-Tenant-ID")
    return await apply_payment_succeeded(_store(request), payload, _payment(request))


@router.post(
    "/internal/lease-violate",
    response_model=Lease,
    include_in_schema=False,
)
async def ingest_lease_violation(request: Request, body: LeaseViolate) -> Lease:
    """AIuditor violation hop. Suspend, stop, or refund unused."""

    require_internal_settle(request)
    tenant_id = require_tenant_id(request)
    return await apply_lease_violation(
        _store(request),
        tenant_id,
        body.lease_id,
        operation_id=body.operation_id,
        action=body.action,
        reason=body.reason,
        payment=_payment(request),
    )


@router.post("/jobs", response_model=CertJob, status_code=status.HTTP_201_CREATED)
async def schedule_job(request: Request, body: JobCreate) -> CertJob | JSONResponse:
    store = _store(request)
    tenant_id, writer, device = await require_device_owner(request, store, body.device_id)
    if body.kind is JobKind.SELL_PAUSE and not writer.human:
        raise HTTPException(403, "A human tenant session is required to change selling")
    await _refuse_banned_device(tenant_id, body.device_id)
    if body.kind is JobKind.SELL_PAUSE and body.resume:
        # A pause that ends now. The Host reports selling on the result.
        return enqueue_sell_resume(
            store,
            tenant_id=tenant_id,
            device_id=body.device_id,
        )
    if body.kind is JobKind.SELL_PAUSE:
        # Same agent-jobs channel as lease_stop. Not path_b. Not a second bus.
        return enqueue_sell_pause(
            store,
            tenant_id=tenant_id,
            device_id=body.device_id,
            until=body.until,
        )
    if body.kind in {JobKind.LEASE_STOP, JobKind.LEASE_START}:
        # Additive operator JWT door. Does not replace POST /site/jobs.
        # Enqueue is not an apply. Host pulls GET /agent/jobs.
        # lease_start only for an existing lease row — not a second payment path.
        if body.lease_id is None:
            raise HTTPException(
                status_code=422, detail=f"{body.kind.value} requires lease_id"
            )
        store.reload_host_eligibility(tenant_id, tables=("leases",))
        lease = store.leases_for(tenant_id).get(body.lease_id)
        if lease is None or lease.device_id != device.id:
            raise HTTPException(status_code=404, detail="Lease not found")
        if body.kind is JobKind.LEASE_STOP:
            job = enqueue_lease_stop(store, lease)
            if job is None:
                raise HTTPException(status_code=404, detail="Lease not found")
            return job
        try:
            return await enqueue_lease_start_when_fresh(store, lease)
        except HostUnavailableTransient as exc:
            from controlplane_api.metrics import finish_host_selection, note_host_selection

            note_host_selection("transient_503")
            finish_host_selection(exc.status_code)
            return _lease_json(
                exc.status_code,
                exc.code,
                exc.detail,
                headers={"Retry-After": str(exc.retry_after_s)},
            )
    if body.kind is JobKind.PATH_B:
        return enqueue_lab_envelope_job(store, tenant_id=tenant_id, device=device)
    if body.kind is JobKind.COMPACT_CERT:
        return await enqueue_compact_cert_job_async(
            store, tenant_id=tenant_id, device=device, program=_program(request)
        )
    suite_id = body.suite_id
    job = CertJob(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        device_id=body.device_id,
        suite_id=suite_id,
        kind=body.kind,
        until=body.until,
        created_at=datetime.now(UTC),
    )
    store.jobs_for(tenant_id)[job.id] = job
    return job


@router.post(
    "/lab/soaks",
    response_model=LabSoakQueued,
    status_code=status.HTTP_201_CREATED,
    summary="Queue a lab soak on one ready lab host of a class",
    description=(
        "Control-plane intake after metadata crawl + fit-filter. Picks one "
        "ready lab=true host for class_id. Optionally enqueues lab_pull "
        "(host would fetch weights; plane never downloads). Then sustained Host certification. "
        "Catalog tagging stays on the lab scorecard path. Internal token only: "
        "this hop has no lease renter."
    ),
)
async def queue_lab_soak(request: Request, body: LabSoakCreate) -> LabSoakQueued:
    # No lease renter to bind an owner JWT. Internal token only.
    require_internal_settle(request)
    tenant_id = require_tenant_id(request)
    device, soak, pull = await queue_lab_soak_for_class(
        _store(request),
        tenant_id=tenant_id,
        class_id=body.class_id,
        catalog_id=body.catalog_id,
        artifact_name=body.artifact_name,
        file_hash=body.file_hash,
        quant=body.quant,
        runtime=body.runtime,
        source_ref=body.source_ref,
        enqueue_pull=body.enqueue_pull,
        admission_id=body.admission_id,
        size_bytes=body.size_bytes,
    )
    from hypermesh_service.lab_reports import admission_assignment
    return LabSoakQueued(
        lab_assignment=admission_assignment(soak),
        device_id=device.id,
        class_id=body.class_id,
        catalog_id=soak.catalog_id or body.catalog_id,
        soak_job_id=soak.id,
        pull_job_id=pull.id if pull is not None else None,
    )


@router.post(
    "/catalog/promote",
    response_model=CatalogEntry,
    status_code=status.HTTP_201_CREATED,
    summary="Promote an allowed upload into a class-scoped catalog row",
    description=(
        "AIuditor admission allow hops here. Creates an origin=upload stub for "
        "the intended class only. certified stays false until a green lab "
        "scorecard stamps decode_tok_s + digest. Deny never calls this. "
        "Internal token only: this hop has no lease renter."
    ),
)
async def promote_catalog(request: Request, body: CatalogPromote) -> CatalogEntry:
    # No lease renter to bind an owner JWT. Internal token only.
    require_internal_settle(request)
    tenant_id = require_tenant_id(request)
    from hypermesh_service.catalog_promote import promote_upload_catalog

    return promote_upload_catalog(_store(request), tenant_id, body)


_SITE_JOB_SECURITY = [{"SiteMachineToken": []}]


@router.post(
    "/site/jobs",
    response_model=SiteJobView,
    status_code=status.HTTP_201_CREATED,
    summary="Enqueue lease_stop for a site-scoped box",
    description=(
        "Authorization: Bearer <spanopticon-machine-site-token>. "
        "Writes the existing agent-jobs channel. Selling changes require a human session. "
        "lease_stop requires lease_id (no omit-for-active). Enqueue is not an apply. "
        "Host must report the result. Device.site_id must equal the token site. "
        "Not path_b. Hypermesh / Hyperme.sh."
    ),
    openapi_extra={"security": _SITE_JOB_SECURITY},
)
async def enqueue_site_agent_job(request: Request, body: SiteJobCreate) -> SiteJobView:
    principal = _require_site_machine_token(request)
    job = enqueue_site_job(_store(request), principal, body)
    return job_to_site_view(job)


@router.get(
    "/site/jobs/{job_id}",
    response_model=SiteJobView,
    summary="Poll a site-enqueued job result",
    description=(
        "Authorization: Bearer <spanopticon-machine-site-token>. "
        "Poll until status is passed or failed. Cross-site id is 404. "
        "sell_pause result includes Host-reported sell_state. "
        "Never passed=true with sell_state n/a."
    ),
    openapi_extra={"security": _SITE_JOB_SECURITY},
)
async def get_site_agent_job(request: Request, job_id: uuid.UUID) -> SiteJobView:
    principal = _require_site_machine_token(request)
    job = site_job_or_404(_store(request), principal, job_id)
    return job_to_site_view(job)


@router.get(
    "/site/devices/{device_id}",
    response_model=SiteHostPosture,
    summary="Read last Host-reported sell_state for a site-scoped box",
    description=(
        "Authorization: Bearer <spanopticon-machine-site-token>. "
        "Echoes Device.sell_state last written by Host heartbeat or a "
        "sell_pause result. lease_stop does not set this field. "
        "Omit on heartbeat leaves last known. Default n/a until Host reports. "
        "Not path_b_state. Not fyber.receipt/v0. Cross-site / unbound → 404. "
        "Hypermesh / Hyperme.sh."
    ),
    openapi_extra={"security": _SITE_JOB_SECURITY},
)
async def get_site_host_posture(
    request: Request, device_id: uuid.UUID
) -> SiteHostPosture:
    principal = _require_site_machine_token(request)
    device = device_in_site(_store(request), principal, device_id)
    return device_to_site_posture(device)


async def retire_replaced(store, tenant_id, device_id, *, payment, actor: str) -> None:
    """Retire the install a same-owner enrollment replaces.

    After a partial revocation the old host is already retired locally and can
    no longer authenticate here, so the replacement proceeds; retrying the old
    host's de-enroll finishes revocation at the remaining authorities.
    """
    from hypermesh_service.machine_identity import RevocationPending

    try:
        await deenroll_device(
            store, tenant_id, device_id, payment=payment,
            actor=actor, reason="host_replaced",
        )
    except RevocationPending as exc:
        if not exc.partial:
            raise
        logger.warning("replaced host revocation pending device_id=%s", device_id)


ENROLLMENT_PERSIST_FAILURES = Counter(
    "hypermesh_enrollment_persist_failures_total",
    "Host enrollments refused because the database write did not commit.",
)

@router.post("/agent/enroll/{device_id}", status_code=204, responses={200: {"description": "Synthetic TEST enrollment"}})
async def enroll_managed_host(request: Request, device_id: uuid.UUID, body: ScopedEnrollment):
    from starlette.concurrency import run_in_threadpool

    tenant_id = require_enroll_tenant(request)
    store = _store(request)
    session_factory = getattr(store._persist, "session_factory", None)
    if session_factory is None:
        raise HTTPException(503, "Managed fleet enrollment requires persistent storage")
    if body.synthetic_terms_version is not None:
        await lab_controller.check_authority(tenant_id, device_id)
    else:
        await _refuse_banned_device(tenant_id, device_id)
    if await run_in_threadpool(enroll_scoped, session_factory, tenant_id, device_id, body):
        note_enrollment(store, tenant_id)
    if body.synthetic_terms_version:
        from starlette.responses import JSONResponse
        return JSONResponse({"synthetic_terms_version": body.synthetic_terms_version},
                            headers={"Cache-Control": "no-store"})
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.post("/agent/enroll", response_model=AgentEnrollResponse)
async def agent_enroll(request: Request, body: AgentEnrollRequest) -> AgentEnrollResponse:
    tenant_id = require_enroll_tenant(request)
    store = _store(request)
    matched, used = store.device_by_enroll_token(tenant_id, body.enroll_token)
    if matched is None:
        if used is not None:
            raise HTTPException(status_code=409, detail="Enroll token already used")
        raise HTTPException(status_code=401, detail="Invalid enroll token")
    if matched.serial.startswith(MANAGED_FLEET_SERIAL):
        raise HTTPException(status_code=401, detail="Invalid enroll token")
    await _refuse_banned_device(tenant_id, matched.id)
    require_experimental_admission(matched.class_id)
    if body.role is not None and body.role is not matched.role:
        raise HTTPException(
            status_code=422,
            detail="role must match the enroll-token pin",
        )
    if matched.archived_at is not None:
        raise HTTPException(status_code=410, detail="Host archived; register a new box")
    name = (body.host_name or "").strip()
    key = (body.wg_public_key or "").strip()
    if bool(name) != bool(key):
        raise HTTPException(status_code=422, detail="host_name and wg_public_key must be supplied together")
    if key:
        try:
            decoded = base64.b64decode(key, validate=True)
        except (ValueError, binascii.Error):
            decoded = b""
        if len(decoded) != 32 or not any(decoded):
            raise HTTPException(status_code=422, detail="invalid WireGuard public key")
        replaced = None
        for other in store.devices_for(tenant_id).values():
            if other.id == matched.id:
                continue
            if other.wg_public_key == key:
                raise HTTPException(status_code=409, detail="WireGuard key already registered; generate a fresh key")
            if other.archived_at is None and other.enrolled and other.host_name == name:
                # Re-enrolling under the same name for the same host owner
                # replaces that install. An enroll token proves no account,
                # so it never replaces a browser-registered install, whose
                # owner is authenticated; anyone else's host keeps the name.
                if other.host_org_id != matched.host_org_id or other.serial.startswith(("installation:", MANAGED_FLEET_SERIAL)):
                    raise HTTPException(status_code=409, detail="host name already enrolled")
                replaced = other.id
        if matched.wg_public_key and matched.wg_public_key != key:
            raise HTTPException(status_code=409, detail="key identity cannot change; retire and register a new box")
        if replaced is not None:
            await retire_replaced(
                store, tenant_id, replaced, payment=_payment(request), actor=f"device:{matched.id}",
            )
    secret = new_device_secret()
    prefix = device_secret_prefix(secret)
    enrolled = matched.model_copy(
        update={
            "enrolled": True,
            "host_name": name or matched.host_name,
            "wg_public_key": key or matched.wg_public_key,
            "enroll_token_used_hash": matched.enroll_token_hash,
            "enroll_token_hash": None,
            "device_secret_hash": hash_device_secret(secret),
            "credential_prefix": prefix,
            "last_image_hash": body.image_hash or matched.last_image_hash,
            "role": matched.role,
            "host_type": body.host_type if body.host_type is not None else matched.host_type,
        }
    )
    try:
        write_transition(store, "devices", enrolled)
    except WireGuardKeyConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except Exception:
        # The enrollment row was not committed. Never hand the host a
        # credential it cannot use; it must retry with the same token.
        logger.exception("enrollment not persisted device_id=%s", matched.id)
        ENROLLMENT_PERSIST_FAILURES.inc()
        raise HTTPException(status_code=503, detail="Enrollment could not be saved; retry") from None
    note_enrollment(store, tenant_id)
    # A supervisor is not a model host. Missing host_type fails closed.
    if (enrolled.role is PlaneRole.HOST and offers_model_lease(enrolled.host_type)
            and enrolled.class_id != DARWIN_LAB_CLASS_ID):
        await enqueue_host_cert_job_async(
            store,
            tenant_id=tenant_id,
            device=enrolled,
            program=_program(request),
        )
    return AgentEnrollResponse(
        device_id=enrolled.id,
        credential_prefix=prefix,
        device_secret=secret,
        role=enrolled.role,
    )


@router.post("/agent/scorecard", response_model=ScorecardRecord)
async def agent_scorecard(request: Request, body: ScorecardReport) -> ScorecardRecord:
    store = _store(request)
    device = await _require_device_auth(request, store, body.device_id, allow_recertification=True)
    from hypermesh_service.recertification import certification_slot
    with certification_slot(store, device):
        device = store.devices_for(device.tenant_id)[device.id]
        if getattr(getattr(request, "state", None), "recertification_only", False) is True:
            assigned = store.jobs_for(device.tenant_id).get(body.certification_job_id)
            if (assigned is None or assigned.device_id != device.id
                    or assigned.tenant_id != device.tenant_id
                    or assigned.kind not in {JobKind.PATH_B, JobKind.COMPACT_CERT}
                    or not assigned.environment_hash
                    or assigned.environment_hash != device.observed_environment_hash
                    or assigned.environment_hash != body.environment_hash):
                raise HTTPException(403, "A current assigned recertification job is required")
        assigned = store.jobs_for(device.tenant_id).get(body.certification_job_id)
        from hypermesh_service.fleet_benchmarks import fleet_job
        if (device.required_certification_protocol and not fleet_job(assigned)) or body.prompt_pack in SUSTAINED_PROTOCOLS or (assigned and assigned.suite_id in SUSTAINED_PROTOCOLS):
            raise HTTPException(409, "Use the sustained certification result endpoint")
        row = await record_agent_scorecard(
            assigned, store,
            device.tenant_id,
            device,
            catalog_id=body.catalog_id,
            environment_hash=body.environment_hash,
            certification_job_id=body.certification_job_id,
            image_hash=body.image_hash,
            runtime=body.runtime,
            prompt_pack=body.prompt_pack,
            sample_ms=body.sample_ms,
            decode_tok_s=body.decode_tok_s,
            sustained=body.sustained,
            measurement=body.measurement,
            tag_catalog=assigned is not None and body.environment_hash is not None,
            thermal_c=body.thermal_c if body.thermal_c is not None else device.last_thermal_c,
            image_ref=body.image_ref,
        )
        await maybe_record_lab_envelope(
            store,
            device.tenant_id,
            device,
            row,
            program=_program(request),
        )
        return row


@router.post("/agent/heartbeat", response_model=AgentHeartbeatResponse)
async def agent_heartbeat(request: Request, body: AgentHeartbeatRequest) -> AgentHeartbeatResponse:
    store = _store(request)
    device = await _require_device_auth(request, store, body.device_id)
    tenant_id = device.tenant_id
    from hypermesh_service.recertification import certification_slot
    with certification_slot(store, device):
        device = store.devices_for(tenant_id)[device.id]
        name = (body.host_name or "").strip() or device.host_name
        if device.serial.startswith(MANAGED_FLEET_SERIAL) and name != managed_alias(device.serial):
            raise HTTPException(409, "Managed fleet host name is fixed")
        if name:
            for other in store.devices_for(tenant_id).values():
                if other.id != device.id and other.enrolled and other.archived_at is None and other.host_name == name:
                    raise HTTPException(status_code=409, detail="host name already enrolled")
        now = datetime.now(UTC)
        if body.health is not None:
            device = await run_in_threadpool(store.observe_reboot_health, device, body.health)
        reported = body.health.host_type if body.health is not None else None
        # Omitted host_type keeps the stored value. It does not become model.
        host_type = device.host_type if reported is None else reported
        updated = device.model_copy(
            update={
                "last_heartbeat_at": now,
                "host_name": name,
                "host_type": host_type,
                "last_image_hash": body.image_hash or device.last_image_hash,
                # Telemetry only. Not Path B / catalog certification.
                "last_loaded_model_hash": body.loaded_model_hash or device.last_loaded_model_hash,
                "last_uptime_s": body.uptime_s if body.uptime_s is not None else device.last_uptime_s,
                "last_thermal_c": body.thermal_c if body.thermal_c is not None else device.last_thermal_c,
                "sell_state": (device.sell_state if body.sell_state in (None, SellState.PAUSED)
                               else body.sell_state),
            }
        )
        reported_shape = body.hardware_shape if updated.role is PlaneRole.HOST else None
        from hypermesh_service.recertification import (
            CERT_KINDS, certification_current, observe_environment, occupied_for_certification, renew_if_due,
        )
        from hypermesh_service.strix_vulkan import VULKAN_CLASSES

        updated = observe_environment(updated, body.environment_hash, now=now)
        if reported_shape is not None:
            signature = reported_shape.signature
            changes = {"hardware_shape_signature": signature}
            if device.hardware_shape_signature and signature != device.hardware_shape_signature:
                changes.update(certified_environment_hash=None, environment_changed_at=now,
                               path_b_state=PathBState.UNCERTIFIED)
            updated = updated.model_copy(update=changes)
        # Upsert drops this replica's cached /nodes and host chooser. Others wait out the TTL.
        if body.health is None:
            await store.save_agent_device(updated)
        else:
            # Reconciliation must never see a new heartbeat with the previous build.
            await store.save_heartbeat(updated, heartbeat_health(store, updated, body.health, now))
        note_heartbeat(tenant_id, updated.id)
        notify_url = getattr(request.app.state, "heartbeat_notify_url", None)
        if isinstance(notify_url, str) and notify_url:
            try:
                await notify_device_heartbeat(notify_url, tenant_id, updated.id)
            except Exception:
                logger.info("heartbeat notify skipped device_id=%s", updated.id)
        shape_signature = updated.hardware_shape_signature
        shape_approved = None
        if shape_signature is not None:
            from hypermesh_service.certification_shape_registry import approved, observe

            try:
                if reported_shape is not None:
                    await observe(tenant_id, reported_shape)
                shape_approved = await approved(tenant_id, shape_signature)
            except HTTPException as exc:
                if exc.status_code != 503:
                    raise
                logger.warning("hardware shape registry unavailable device_id=%s", updated.id)
        if updated.role is PlaneRole.HOST:
            from hypermesh_service.certification_shape import reconcile_shape_intake
            qualified = reconcile_shape_intake(updated, shape_approved)
            if qualified is not updated:
                updated = qualified
                await store.save_agent_device(updated)
        certifications_enabled = updated.path_a.intake_result == "accepted" or shape_signature is None
        from hypermesh_service.declared_labs import reconcile as reconcile_test_lab
        lab_admission = await reconcile_test_lab(store, updated, now=now)
        if lab_admission is True:
            updated = store.devices_for(tenant_id)[updated.id]
        deferred_initial = (
            certifications_enabled and not updated.observed_environment_hash
            and updated.last_path_b_at is None
            and not any(job.device_id == updated.id and job.kind in CERT_KINDS
                        for job in store.jobs_for(tenant_id).values())
        )
        if (
            certifications_enabled
            and (deferred_initial or (reported is not None and reported is not device.host_type))
            and updated.role is PlaneRole.HOST
            and offers_model_lease(updated.host_type)
            and updated.class_id not in {DARWIN_LAB_CLASS_ID, *VULKAN_CLASSES}
            and not updated.required_certification_protocol
        ):
            await enqueue_host_cert_job_async(
                store,
                tenant_id=tenant_id,
                device=updated,
                program=_program(request),
            )
        if certifications_enabled:
            await renew_if_due(store, updated, now=now, program=_program(request),
                               prefer_series=bool(body.health and body.health.certification_series_v3))
        updated = store.devices_for(tenant_id)[updated.id]
        from hypermesh_service.certification_convergence import (
            certification_block_category, certification_progress,
        )

        category = certification_block_category(store, updated, now=now)
        from hypermesh_service.recertification import reboot_certification_current
        from hypermesh_service.shared_capacity import native_maintenance_clear

        recovering = updated.reboot_required and updated.class_id in VULKAN_CLASSES
        current = (reboot_certification_current(updated, now=now) if recovering
                   else certification_current(updated, now=now))
        native_due = bool(
            certifications_enabled and shape_signature and updated.observed_environment_hash
            and (updated.class_id == DARWIN_LAB_CLASS_ID or updated.class_id in VULKAN_CLASSES)
            and (updated.sell_state in ("paused", "n/a", "selling") or updated.reboot_required)
            and not placement_blocked(updated)
            and not current
            and not occupied_for_certification(store, updated)
            and await native_maintenance_clear(store, updated)
        )
        return AgentHeartbeatResponse(
            device_id=updated.id,
            native_certification_due=native_due,
            reboot_certification_current=bool(recovering and current and certifications_enabled
                                              and shape_signature and not placement_blocked(updated)),
            hardware_shape_signature=shape_signature,
            hardware_shape_approved=shape_approved,
            path_b_state=updated.path_b_state,
            sell_state=updated.sell_state,
            accepted_at=now,
            certification_block_category=category.value,
            certification_progress=certification_progress(store, updated, category, now=now),
        )


@router.get(
    "/agent/jobs",
    response_model=None,
    summary="Pull the next job for this device",
    description=(
        "lab_pull is not returned when health.disk_free_bytes is absent, or "
        "when free space plus health.model_cache_evictable_bytes, if that "
        "field is present, is below the catalog weight size plus 10% and "
        "2 GiB. Cert jobs for that same catalog, including the soak, stay "
        "pending with the pull. The skip reason is stored on each held job. "
        "Model size is the catalog row, not infra config. Lease and sell "
        "jobs are unchanged."
    ),
    responses={200: {"model": AgentJob}, 204: {"description": "No pending job"}},
)
async def agent_pull_job(request: Request, device_id: uuid.UUID) -> AgentJob | Response:
    from hypermesh_service.machine_identity import LocalIntrospectionUnavailable
    from hypermesh_service.private_models.renter import model_poll_slot

    store = _store(request)
    test = os.getenv("HYPERMESH_DEPLOYMENT_TIER") == "test"
    try:
        device = await _require_device_auth(request, store, device_id, allow_recertification=True)
    except LocalIntrospectionUnavailable as exc:
        # The Host already waits once on this signal, outside our DB session.
        if test:
            logger.warning("TEST job poll unavailable connect")
            exc.headers = {"Retry-After": "1"}
        raise
    except HTTPException as exc:
        if test and exc.status_code == 503:
            logger.warning("TEST job poll unavailable auth")
        raise
    try:
        async with model_poll_slot(device):
            return await _agent_pull_selected(request, store, device)
    except HTTPException as exc:
        if test and exc.status_code == 503:
            logger.warning("TEST job poll unavailable selection")
        raise


async def _agent_pull_selected(request, store, device):
    from hypermesh_service.fleet_benchmarks import claim_next, dispatchable
    from hypermesh_service.persist import MemoryPersistSession

    persistent = not isinstance(store._persist, MemoryPersistSession)
    if getattr(getattr(request, "state", None), "recertification_only", False) is True:
        # Authentication has checked fresh intake and credential authority.
        # Recover only this environment's assigned cert; customer/private work
        # and ordinary model pulls remain behind the full certification gate.
        store.reload_host_eligibility(device.tenant_id, tables=("jobs", "catalog", "leases"))
        device = store.devices_for(device.tenant_id)[device.id]
        job = next_agent_job(store, device, recertification_only=True)
        if job is None and persistent:
            job = await claim_next(device, capacity=store.shared_capacity)
        if job is None or (persistent and not await dispatchable(device, job, capacity=store.shared_capacity)):
            # The poll was authorized. An empty recovery queue must never
            # fall through to private or customer workload selection.
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        return agent_workload(store, device, job)
    from hypermesh_service.private_models.validation import next_lab_job
    private_job = await next_lab_job(device)
    if private_job is not None:
        return private_job
    if os.environ.get("HYPERMESH_MODEL_RENTER_ENABLED") == "1" or os.environ.get("HYPERMESH_MODEL_OPERATIONS_ENABLED") == "1":
        from hypermesh_service.private_models.renter import refresh_device_jobs
        await refresh_device_jobs(store, device)
    for _ in range(100):
        job = next_agent_job(store, device)
        if job is None and persistent:
            job = await claim_next(device, capacity=store.shared_capacity)
        if job is None or (persistent and not await dispatchable(device, job, capacity=store.shared_capacity)):
            return Response(status_code=status.HTTP_204_NO_CONTENT)
        if job.kind == JobKind.LEASE_START:
            lease = store.lease_by_id(device.tenant_id, job.lease_id)
            if lease is not None and lease.device_id == device.id:
                await require_shared_reservation(store, lease)
        if job.kind == JobKind.LEASE_START and (job.source_ref or "").startswith("hmblob:"):
            from hypermesh_service.private_models.renter import renter_workload
            try:
                return await renter_workload(device, job)
            except HTTPException as exc:
                if exc.status_code not in (403, 404, 409, 410):
                    raise
                # Pending-only claim: a result accepted on another replica keeps its row.
                store.claim_job_result(device.tenant_id, job.id, {
                    "status": JobStatus.FAILED, "completed_at": datetime.now(UTC),
                    "dispatch_skip_reason": "Private start authorization is no longer valid",
                })
                continue
        try:
            return agent_workload(store, device, job)
        except HTTPException as exc:
            if job.kind != JobKind.LEASE_START or exc.status_code not in (403, 404, 409, 410):
                raise
            store.claim_job_result(device.tenant_id, job.id, {
                "status": JobStatus.FAILED, "completed_at": datetime.now(UTC),
                "dispatch_skip_reason": "Lease start authorization is no longer valid",
            })
    raise HTTPException(503, "Job backlog requires reconciliation")



@router.post("/agent/jobs/{job_id}/result", response_model=CertJob)
async def agent_job_result(request: Request, job_id: uuid.UUID, body: JobResultBody) -> CertJob:
    from hypermesh_service.private_models.validation import lab_result
    private_result = await lab_result(request, job_id, body)
    if private_result is not None:
        return private_result
    store = _store(request)
    tenant_id = require_tenant_id(request)
    if os.environ.get("HYPERMESH_MODEL_RENTER_ENABLED") == "1" or os.environ.get("HYPERMESH_MODEL_OPERATIONS_ENABLED") == "1":
        from hypermesh_service.private_models.renter import result_job
        job = await result_job(tenant_id, job_id)
    else:
        job = store.jobs_for(tenant_id).get(job_id)
    if job is None:
        store.reload_host_eligibility(tenant_id, tables=("jobs",))
        job = store.jobs_for(tenant_id).get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    from hypermesh_service.fleet_benchmarks import fleet_job

    await _require_device_auth(request, store, job.device_id, allow_recertification=fleet_job(job))
    if job.kind in {JobKind.PATH_B, JobKind.COMPACT_CERT}:
        from hypermesh_service.recertification import certification_slot
        device = store.devices_for(tenant_id)[job.device_id]
        with certification_slot(store, device):
            current = store.jobs_for(tenant_id).get(job_id, job)
            return await _apply_agent_job_result(request, store, tenant_id, job_id, current, body)
    if (job.source_ref or "").startswith("hmblob:"):
        from hypermesh_service.private_models.renter import private_result_slot
        async with private_result_slot(store, tenant_id, job.device_id):
            from hypermesh_service.private_models.renter import result_job
            current = await result_job(tenant_id, job_id)
            if current is None or current.device_id != job.device_id:
                raise HTTPException(409, "Private job changed while waiting for its result slot")
            job = current
            await _require_device_auth(request, store, job.device_id)
            return await _apply_agent_job_result(request, store, tenant_id, job_id, job, body)
    return await _apply_agent_job_result(request, store, tenant_id, job_id, job, body)


async def _apply_agent_job_result(request, store, tenant_id, job_id, job, body):
    if job.kind in {JobKind.PATH_B, JobKind.COMPACT_CERT}:
        device = store.devices_for(tenant_id).get(job.device_id)
        from hypermesh_service.fleet_benchmarks import fleet_job
        if device is not None and device.required_certification_protocol and not fleet_job(job):
            raise HTTPException(409, "Use the required sustained certification result endpoint")
    if job.kind in {JobKind.PATH_B, JobKind.COMPACT_CERT} and job.suite_id in SUSTAINED_PROTOCOLS:
        raise HTTPException(409, "Use the sustained certification result endpoint")
    store.jobs.setdefault(tenant_id, {})[job_id] = job
    if (job.kind == JobKind.LEASE_STOP and job.status == JobStatus.PASSED
        and job.lease_id is not None
        and not (job.source_ref or "").startswith("hmblob:")):
        if not body.passed:
            raise HTTPException(409, "Successful stop result cannot be replaced")
        from hypermesh_service.leases import replay_stop_settlement
        await replay_stop_settlement(store, tenant_id, job.lease_id, payment=_payment(request))
        return job
    if (job.source_ref or "").startswith("hmblob:") and job.status != JobStatus.PENDING:
        if ((job.status == JobStatus.PASSED) == body.passed and (job.image_hash or "").strip() == (body.image_hash or "").strip()):
            if body.passed and job.kind == JobKind.LEASE_START:
                await maybe_activate_lease(store, tenant_id, job.lease_id, reauthenticate=lambda: _require_device_auth(request, store, job.device_id), payment=_payment(request))
            if not body.passed and job.kind == JobKind.LEASE_START:
                from hypermesh_service.leases import settle_failed_start
                await settle_failed_start(store, tenant_id, job, payment=_payment(request))
            if body.passed and job.kind == JobKind.LEASE_STOP:
                # A duplicate of a passed stop retries a settlement that failed after the result was recorded.
                from hypermesh_service.leases import replay_private_stop_settlement
                await replay_private_stop_settlement(store, tenant_id, job.lease_id, payment=_payment(request))
            return job
        raise HTTPException(409, "Private job result already recorded with different evidence")
    if body.passed and job.kind == JobKind.LEASE_START and (job.source_ref or "").startswith("hmblob:"):
        # This job came from fresh SQL, not a device-supplied expected hash.
        # Invalid evidence must not create any admission-authority traffic.
        local_hash = (job.file_hash or "").removeprefix("sha256:")
        if len(local_hash) != 64 or (body.image_hash or "").strip() not in {local_hash, "sha256:" + local_hash}:
            raise HTTPException(409, "Private job result hash differs from the assigned model")
        from hypermesh_service.private_models.renter import authorize_lease
        _, scope, _ = await authorize_lease(tenant_id, job.lease_id, job_id=job.id, device_id=job.device_id, require_download=False)
        expected = scope.target["file_sha256"]
        if (body.image_hash or "").strip() not in {expected, "sha256:" + expected}:
            raise HTTPException(409, "Private job result hash differs from the assigned model")
        await _require_device_auth(request, store, job.device_id)
    return await apply_job_result(
        store,
        tenant_id,
        job,
        passed=body.passed,
        environment_hash=body.environment_hash,
        image_hash=body.image_hash,
        sell_state=body.sell_state,
        unbenchable_reason=body.unbenchable_reason,
        until=body.until,
        result_device_id=body.device_id,
        egress_ok=body.egress_ok,
        egress_reason=body.egress_reason,
        payment=_payment(request),
        program=_program(request),
        reauthenticate=lambda: _require_device_auth(request, store, job.device_id),
    )


@router.get(
    "/agent/tunnel",
    response_model=None,
    responses={
        200: {"model": AgentTunnelResponse},
        204: {"description": "No tunnel for this device"},
        409: {
            "model": TunnelSyncError,
            "description": (
                "Allocated tunnel has no host public key "
                "(device.wg_public_key and tunnel.peer_public_key are empty). "
                "POST /api/v1/hypermesh/agent/tunnel/peer first. "
                "Revoked tunnels are unchanged. No private key is minted."
            ),
        },
    },
)
async def agent_get_tunnel(
    request: Request, device_id: uuid.UUID | None = None
) -> AgentTunnelResponse | JSONResponse | Response:
    store = _store(request)
    device = await _require_device_auth(request, store, device_id)
    tunnel = store.tunnel_for_device(device.tenant_id, device.id)
    if tunnel is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    if tunnel.status is TunnelStatus.ALLOCATED:
        key = registered_peer_public_key(device, tunnel)
        if not key:
            error = TunnelSyncError(
                code=PEER_PUBLIC_KEY_NOT_REGISTERED,
                detail=PEER_PUBLIC_KEY_NOT_REGISTERED_DETAIL,
            )
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content=error.model_dump(),
            )
        if not (tunnel.peer_public_key or "").strip():
            tunnel = tunnel.model_copy(update={"peer_public_key": key})
    return tunnel.to_agent_response()


@router.post("/agent/tunnel/peer", response_model=AgentTunnelResponse)
async def agent_propose_tunnel_peer(
    request: Request, body: TunnelPeerPropose
) -> AgentTunnelResponse:
    """Host posts its WireGuard public key. The plane never sees the private key."""

    store = _store(request)
    device = await _require_device_auth(request, store, None)
    key = body.peer_public_key.strip()
    async with request.app.state.tunnel_peer_write_lock:
        await run_in_threadpool(_register_tunnel_peer_key, store, device.tenant_id, device.id, key)
    tunnel = store.tunnel_for_device(device.tenant_id, device.id)
    if tunnel is None:
        raise HTTPException(status_code=404, detail="Tunnel not found")
    if tunnel.status is TunnelStatus.REVOKED:
        raise HTTPException(status_code=409, detail="Tunnel is revoked")
    updated = tunnel.model_copy(update={"peer_public_key": key, "peer_private_key": None})
    store.tunnels_for(device.tenant_id)[updated.id] = updated
    return updated.to_agent_response()


def _register_tunnel_peer_key(
    store: HypermeshStore, tenant_id: uuid.UUID, device_id: uuid.UUID, key: str,
) -> None:
    # A device row can be locked by an async transaction on this same API loop.
    devices = store.devices_for(tenant_id)
    device = devices.get(device_id)
    if device is None:
        raise HTTPException(status_code=401, detail="Invalid device credential")
    if device.wg_public_key and device.wg_public_key != key:
        raise HTTPException(status_code=409, detail="key identity cannot change; retire and register a new box")
    if device.wg_public_key != key:
        try:
            devices[device.id] = device.model_copy(update={"wg_public_key": key})
        except WireGuardKeyConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None


@router.post("/agent/tunnel/ack", response_model=AgentTunnelResponse)
async def agent_tunnel_ack(request: Request, body: TunnelAckBody) -> AgentTunnelResponse:
    store = _store(request)
    device = await _require_device_auth(request, store, None)
    tunnel = store.tunnel_for_device(device.tenant_id, device.id)
    if tunnel is None:
        raise HTTPException(status_code=404, detail="Tunnel not found")
    if not body.applied:
        raise HTTPException(status_code=400, detail="applied must be true")
    if tunnel.status is TunnelStatus.REVOKED:
        raise HTTPException(status_code=409, detail="Tunnel is revoked")
    updated = tunnel.model_copy(update={"ack_applied": True})
    store.tunnels_for(device.tenant_id)[updated.id] = updated
    await maybe_activate_lease(store, device.tenant_id, updated.lease_id, reauthenticate=lambda: _require_device_auth(request, store, device.id), payment=_payment(request))
    return updated.to_agent_response()


@router.get(
    "/agent/updates/{channel}",
    response_model=None,
    summary="Signed agent update for one channel",
    description=(
        "Authorization: Bearer <device_secret> and X-Tenant-ID, same as the "
        "other /api/v1/hypermesh/agent/ routes. Query device_id is the same "
        "cross-check as GET /agent/jobs. channel is test or prod. "
        "Reads the configured channel index and returns "
        "version, commit, release_id, build, and a read-only URL per artifact. TEST may use the public Host GitHub archive. "
        "Azure delivery uses a user-delegation SAS at "
        "{channel}/{release_id}/{name}. release_id is required and returned "
        "unchanged. On test it must equal {build}-{commit[:12]}. On prod it "
        "must equal version (X.Y.Z). A missing or mismatched release_id is "
        "503. Unknown index or artifact keys are 503. build is a JSON "
        "integer from 1 through the int64 maximum on both channels. The plane "
        "does not verify the GPG signature or the sha256; the host does. "
        "SAS query strings are not logged. 204 when nothing is published. "
        "503 with Retry-After when storage is unreachable or the index is "
        "malformed. Rate limited per device."
    ),
    responses={
        200: {"model": AgentUpdateResponse},
        204: {"description": "Nothing published on this channel"},
        429: {"description": "Per-device rate limit"},
        503: {"description": "Update storage is unreachable"},
    },
)
async def agent_updates(
    request: Request,
    channel: Literal["test", "prod"],
    device_id: uuid.UUID,
) -> AgentUpdateResponse | Response:
    store = _store(request)
    device = await _require_device_auth(request, store, device_id)
    runtime = _agent_updates(request)
    try:
        reservation = runtime.limiter.allow(device.id)
    except UpdateSourceCoolingDown as cooling:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="update source unavailable",
            headers={"Retry-After": str(cooling.retry_after)},
        ) from None
    except UpdateRateLimited as limited:
        _update_log.info("agent update rate limited device=%s", device.id)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="rate limited",
            headers={"Retry-After": str(limited.retry_after)},
        ) from None
    try:
        release = await runtime.source.release(channel)
    except ReleaseNotFound:
        _update_log.info("agent update channel=%s has no release", channel)
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    except ManifestRejected as rejected:
        runtime.limiter.source_failed(device.id, reservation, retry_after=runtime.retry_after_s)
        _update_log.warning(
            "agent update channel=%s manifest rejected reason=%s",
            channel,
            _update_reason(rejected),
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="update source unavailable",
            headers={"Retry-After": str(runtime.retry_after_s)},
        ) from None
    except UpdateSourceUnavailable as unavailable:
        runtime.limiter.source_failed(device.id, reservation, retry_after=runtime.retry_after_s)
        _update_log.warning(
            "agent update channel=%s unavailable reason=%s",
            channel,
            _update_reason(unavailable),
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="update source unavailable",
            headers={"Retry-After": str(runtime.retry_after_s)},
        ) from None
    _update_log.info(
        "agent update served channel=%s device=%s release_id=%s build=%s artifacts=%s",
        channel,
        device.id,
        release.release_id,
        release.build,
        len(release.artifacts),
    )
    return release


@router.post("/renter/chat/completions")
async def renter_chat_completions(_request: Request, body: ChatCompletionRequest) -> None:
    """Not the product chat path. Customer chat is the Fyber router / chat.test.hyperme.sh.

    Always 409, even when the P2 instance-ready gate would pass (lease
    active + tunnel applied + certified catalog digest). Completions
    never go through this plane.
    """

    del body
    raise HTTPException(status_code=409, detail=INSTANCE_NOT_READY)


@router.post(
    "/site-tokens",
    response_model=SiteMachineTokenIssued,
    status_code=status.HTTP_201_CREATED,
    summary="Mint a Spanopticon machine/site token",
    description=(
        "Site owner organization or host support (operator:support, "
        "purpose=service, internal token). A new site_id is created owned by "
        "the caller's organization. A site with no owner accepts host support "
        "only. Binds a hashed opaque token to one site_id. "
        "Brewnix sites present Authorization: Bearer <spanopticon-machine-site-token>. "
        "Not hm_gw_, not host device_secret, not a renter portal API key. "
        "Plaintext is shown once. Hypermesh / Hyperme.sh plane only."
    ),
)
async def mint_site_machine_token(
    request: Request, body: SiteMachineTokenCreate
) -> SiteMachineTokenIssued:
    tenant_id, writer = await require_device_writer(request)
    store = _store(request)
    site = ensure_site(
        store,
        tenant_id,
        body.site_id,
        creator_org=None if writer.fleet_wide else writer.host_org_id,
    )
    require_site_writer(site, writer)
    raw = new_site_machine_token()
    now = datetime.now(UTC)
    expires_at = None
    if body.expires_in_seconds is not None:
        expires_at = now + timedelta(seconds=body.expires_in_seconds)
    row = SiteMachineToken(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        site_id=body.site_id,
        secret_hash=hash_site_token(raw),
        credential_prefix=site_token_prefix(raw),
        name=body.name,
        created_at=now,
        expires_at=expires_at,
    )
    # The insert is conditional on the site row, under a share lock, still
    # naming the owner checked above (none, for host support on a site
    # without one). If an owner change landed in between, nothing is stored.
    if not store.insert_site_token_if_owner(row, site.owner_org):
        raise HTTPException(status_code=409, detail=SITE_OWNER_CHANGED)
    public = row.to_public()
    return SiteMachineTokenIssued(**public.model_dump(), token=raw)


@router.get(
    "/site-tokens",
    response_model=list[SiteMachineTokenPublic],
    summary="List site machine tokens",
    description="Metadata only. Never returns the plaintext token or secret hash.",
)
async def list_site_machine_tokens(request: Request) -> list[SiteMachineTokenPublic]:
    tenant_id = require_tenant_id(request)
    rows = list(_store(request).site_tokens_for(tenant_id).values())
    rows.sort(key=lambda row: row.created_at, reverse=True)
    return [row.to_public() for row in rows]


@router.get(
    "/site-tokens/me",
    response_model=SiteMachinePrincipal,
    summary="Verify the presented site machine token",
    description=(
        "Authorization: Bearer <spanopticon-machine-site-token>. "
        "Unknown, invalid, expired, or revoked tokens are rejected. "
        "Returns {site_id, token_id, tenant_id}. fyber.auditor, "
        "/site/jobs, and /site/devices call the same helper."
    ),
)
async def verify_site_machine_token_me(request: Request) -> SiteMachinePrincipal:
    return _require_site_machine_token(request)


@router.delete(
    "/site-tokens/{token_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke a site machine token",
    description=(
        "Site owner organization or host support. Another organization gets "
        "403. A site with no owner accepts host support only."
    ),
)
async def revoke_site_machine_token(request: Request, token_id: uuid.UUID) -> None:
    tenant_id, writer = await require_device_writer(request)
    store = _store(request)
    row = store.site_tokens_for(tenant_id).get(token_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Site machine token not found")
    require_site_writer(resolve_site(store, tenant_id, row.site_id), writer)
    if row.revoked_at is None:
        store.site_tokens_for(tenant_id)[row.id] = row.model_copy(
            update={"revoked_at": datetime.now(UTC)}
        )


def _path_site_id(site_id: str) -> str:
    try:
        return normalize_site_id(site_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.get(
    "/sites/{site_id}",
    response_model=SiteView,
    summary="Read a site's owner organization",
    description=(
        "Site owner organization or host support. Lists the organizations of "
        "the active devices bound to the site so host support can choose an "
        "owner for a site that has none."
    ),
)
async def get_site(request: Request, site_id: str) -> SiteView:
    tenant_id, writer = await require_device_writer(request)
    store = _store(request)
    site_id = _path_site_id(site_id)
    stored = stored_site(store, tenant_id, site_id)
    site = stored or resolve_site(store, tenant_id, site_id)
    view = site_view(store, site, stored=stored is not None)
    referenced = stored is not None or bool(view.bound_device_orgs) or any(
        token.site_id == site_id for token in store.site_tokens_for(tenant_id).values()
    )
    if not referenced:
        raise HTTPException(status_code=404, detail=SITE_NOT_FOUND)
    require_site_writer(site, writer)
    return view


@router.put(
    "/sites/{site_id}/owner",
    response_model=SiteView,
    summary="Assign a site's owner organization",
    description=(
        "Host support only (operator:support, purpose=service, internal "
        "token). Sets owner_org, creating the site row if needed. owner_org "
        "must be a host organization of this tenant (422). Every call "
        "revokes all live tokens for the site, even when the owner is "
        "unchanged. Site tokens then act only on "
        "devices of that organization, and only it can mint, revoke, or bind."
    ),
)
async def assign_site_owner(
    request: Request, site_id: str, body: SiteOwnerAssign
) -> SiteView:
    tenant_id, writer = await require_device_writer(request)
    if not writer.fleet_wide:
        raise HTTPException(
            status_code=403, detail="Only host support can assign a site owner"
        )
    store = _store(request)
    site_id = _path_site_id(site_id)
    if not await site_owners.host_organization_in_tenant(store, tenant_id, body.owner_org):
        raise HTTPException(status_code=422, detail=UNKNOWN_ORGANIZATION)
    previous = stored_site(store, tenant_id, site_id)
    previous_owner = previous.owner_org if previous is not None else None
    ensure_site(store, tenant_id, site_id, creator_org=body.owner_org)
    # One transaction sets the owner and revokes every live token for the
    # site, even when the owner looks unchanged: tokens minted under any
    # earlier owner, or by host support for a site without one, must not act
    # for this owner. A mint that commits after this transaction re-reads
    # the owner and revokes its own token before returning it.
    revoked = store.assign_site_owner(tenant_id, site_id, body.owner_org)
    site = stored_site(store, tenant_id, site_id)
    logger.info(
        "site %s in tenant %s owner set from %s to %s; %d site tokens revoked",
        site_id,
        tenant_id,
        previous_owner,
        body.owner_org,
        revoked,
    )
    return site_view(store, site, stored=True)


@router.get("/internal/gateways", response_model=list[GatewayRecord])
async def list_gateways(request: Request) -> list[GatewayRecord]:
    tenant_id = require_tenant_id(request)
    return list(_store(request).gateways_for(tenant_id).values())


@router.post("/internal/gateways", response_model=GatewayIssued, status_code=status.HTTP_201_CREATED)
async def issue_gateway_credential(
    request: Request,
    name: str = "fyber-test-router",
    role: PlaneRole = PlaneRole.GATEWAY,
) -> GatewayIssued:
    require_internal_settle(request)
    tenant_id = require_tenant_id(request)
    store = _store(request)
    raw = new_gateway_secret()
    prefix = gateway_secret_prefix(raw)
    with store.tunnel_allocation_lock(tenant_id):
        store.reload_gateways(tenant_id)
        existing = next((row for row in store.gateways_for(tenant_id).values() if row.name == name), None)
        gateway_id = existing.id if existing else uuid.uuid4()
        record = GatewayRecord(
            id=gateway_id,
            tenant_id=tenant_id,
            name=name,
            secret_hash=hash_gateway_secret(raw),
            credential_prefix=prefix,
            role=role,
            wg_public_key=existing.wg_public_key if existing else None,
            created_at=existing.created_at if existing else datetime.now(UTC),
        )
        store.gateways_for(tenant_id)[record.id] = record
    return GatewayIssued(
        id=record.id,
        name=record.name,
        credential_prefix=prefix,
        service_secret=raw,
        role=record.role,
    )


@router.get("/gateway/identity")
async def gateway_identity(request: Request, response: Response) -> dict:
    """Prove a receiver's registered identity even before it has tickets."""
    record = _require_gateway_auth(request, _store(request))
    response.headers["Cache-Control"] = "no-store"
    return {"gateway_id": str(record.id), "tenant_id": str(record.tenant_id)}


@router.get("/gateway/tunnels", response_model=list[GatewayTunnelResponse])
async def gateway_list_tunnels(request: Request, response: Response) -> list[GatewayTunnelResponse]:
    store = _store(request)
    record = _require_gateway_auth(request, store)
    response.headers["X-Hypermesh-Gateway-Key-Custody"] = "public-v1"
    revoke_expired_tunnels(store, record.tenant_id)
    assigned = [
        t
        for t in store.tunnels_for(record.tenant_id).values()
        if t.assigned_gateway_id == record.id
    ]
    assigned.sort(key=lambda tunnel: tunnel.created_at, reverse=True)
    return [t.to_gateway_response() for t in assigned]


@router.get("/gateway/tunnels/{tunnel_id}", response_model=GatewayTunnelResponse)
async def gateway_get_tunnel(request: Request, tunnel_id: uuid.UUID) -> GatewayTunnelResponse:
    store = _store(request)
    record = _require_gateway_auth(request, store)
    revoke_expired_tunnels(store, record.tenant_id)
    tunnel = store.tunnels_for(record.tenant_id).get(tunnel_id)
    if tunnel is None or tunnel.assigned_gateway_id != record.id:
        raise HTTPException(status_code=404, detail="Tunnel not found")
    return tunnel.to_gateway_response()


@router.post("/gateway/tunnels/keys", response_model=GatewayTunnelResponse)
async def gateway_propose_keys(request: Request, body: RouterKeyPropose) -> GatewayTunnelResponse:
    store = _store(request)
    record = _require_gateway_auth(request, store)
    tunnel = store.tunnels_for(record.tenant_id).get(body.tunnel_id)
    if tunnel is None or tunnel.assigned_gateway_id != record.id:
        raise HTTPException(status_code=404, detail="Tunnel not found")
    if tunnel.status is TunnelStatus.REVOKED:
        raise HTTPException(status_code=409, detail="Tunnel is revoked")
    from hypermesh_service.domain.models import GatewayPublicKey
    key = GatewayPublicKey(public_key=body.server_public_key)
    register_gateway_public_key(store, record, key.public_key)
    return tunnel.to_gateway_response()


def register_gateway_public_key(store, record, public_key):
    with store.tunnel_allocation_lock(record.tenant_id):
        store.reload_gateways(record.tenant_id)
        current = store.gateways_for(record.tenant_id).get(record.id)
        # The authenticated cache entry must still name the current credential.
        if current is None or not hmac.compare_digest(current.secret_hash or "", record.secret_hash or ""):
            raise HTTPException(401, "Invalid gateway service credential")
        peers = [t for t in store.tunnels_for(record.tenant_id).values()
                 if t.assigned_gateway_id == record.id and t.status is TunnelStatus.ALLOCATED]
        if (current.wg_public_key and current.wg_public_key != public_key) or any(t.server_public_key != public_key for t in peers):
            raise HTTPException(409, "Gateway WireGuard key conflicts with its registered identity")
        store.gateways_for(record.tenant_id)[record.id] = current.model_copy(update={"wg_public_key": public_key})




@router.post("/gateway/wireguard", response_model=GatewayPublicKey)
async def gateway_register_wireguard(request: Request, body: GatewayPublicKey):
    store = _store(request)
    record = _require_gateway_auth(request, store)
    register_gateway_public_key(store, record, body.public_key)
    return body


@router.post("/gateway/metrics", response_model=GatewayMetric, status_code=status.HTTP_201_CREATED)
async def gateway_post_metrics(request: Request, body: RouterMetricsBody) -> GatewayMetric:
    store = _store(request)
    record = _require_gateway_auth(request, store)
    metric_id = body.id or uuid.uuid4()
    existing = store.metrics_for(record.tenant_id).get(metric_id)
    if existing is not None:
        return existing
    metric = GatewayMetric(
        id=metric_id,
        tenant_id=record.tenant_id,
        gateway_id=record.id,
        tunnel_id=body.tunnel_id,
        lease_id=body.lease_id,
        bytes_in=body.bytes_in,
        bytes_out=body.bytes_out,
        handshake_count=body.handshake_count,
        recorded_at=datetime.now(UTC),
    )
    store.metrics_for(record.tenant_id)[metric.id] = metric
    return metric


@router.get("/gateway/tickets", response_model=GatewayTicketPull)
async def gateway_list_tickets(request: Request) -> GatewayTicketPull:
    """hm_gw_ pull of signed tickets. Router caches these and honors until exp."""

    store = _store(request)
    record = _require_gateway_auth(request, store)
    store.reload_gateway_tickets(record.tenant_id)
    revoke_expired_tunnels(store, record.tenant_id)
    now = datetime.now(UTC)
    live = [
        issued
        for issued in store.tickets_for(record.tenant_id).values()
        if issued.assigned_gateway_id == record.id and issued.exp > now
    ]
    live.sort(key=lambda row: row.exp, reverse=True)
    revoked = [
        lease_id
        for lease_id in store.revoked_tickets_for(record.tenant_id)
        if all(row.lease_id != lease_id for row in live)
    ]
    devices = store.devices_for(record.tenant_id)
    leases = store.leases_for(record.tenant_id)
    catalog = store.catalog_for(record.tenant_id)
    tickets: list[GatewayTicketRow] = []
    from hypermesh_service import startup_delegation
    for issued in live:
        lease = leases.get(issued.lease_id)
        delegated = None
        fingerprints = []
        if lease is not None and lease.ruleset_version == startup_delegation.RULE:
            if not await startup_delegation.authorized(store, lease, now):
                continue
            scope = startup_delegation.beneficiary(lease)
            fingerprints = startup_delegation.recipient_keys(request, store, scope)
            if not fingerprints:
                continue
            delegated = scope.tenant
        path_b = (
            devices[issued.device_id].path_b_state
            if issued.device_id in devices
            else PathBState.UNCERTIFIED
        )
        cat_id = (lease.catalog_id or "").strip() or None if lease is not None else None
        entry = catalog.get(cat_id) if cat_id else None
        origin = entry.origin if entry is not None else None
        admitted = bool(entry is not None and entry.admission_id is not None)
        tickets.append(
            _ticket_row(
                issued,
                path_b,
                catalog_id=cat_id,
                catalog_origin=origin,
                catalog_admitted=admitted,
                activated_at=lease.activated_at if lease is not None else None,
                renter_organization_id=lease.renter_organization_id if lease is not None else None,
                digest_meters=digest_meter_selection(lease),
            ).model_copy(update={"delegated_tenant_id": delegated,
                                 "delegated_key_fingerprints": fingerprints})
        )
    from hypermesh_service.api_keys import ticket_registry
    renter_keys, ir_keys, revoked_keys, scoped_keys = ticket_registry(request, store, record.tenant_id)
    return GatewayTicketPull(
        tickets=tickets,
        revoked_lease_ids=revoked,
        organization_keys=scoped_keys,
        key_fingerprints=renter_keys,
        ir_key_fingerprints=ir_keys,
        revoked_key_fingerprints=revoked_keys,
    )


@router.get('/internal/key-registry-capabilities',include_in_schema=False)
async def key_registry_capabilities(request: Request):
    require_key_registry(request)
    return {'api_key_registry_version':1}


@router.post(
    "/internal/renter-key-fingerprints",
    include_in_schema=False,
    status_code=status.HTTP_201_CREATED,
)
async def register_renter_key_fingerprint(
    request: Request, body: RenterKeyFingerprintIn
) -> dict[str, str]:
    """Record a renter key fingerprint for the next hm_gw_ ticket pull."""

    tenant_id = require_key_registry_tenant(request)
    fingerprint = _store(request).publish_renter_key_fingerprint(
        tenant_id, body.fingerprint
    )
    return {"fingerprint": fingerprint}


@router.post(
    "/internal/ir-key-fingerprints",
    include_in_schema=False,
    status_code=status.HTTP_201_CREATED,
)
async def register_ir_key_fingerprint(
    request: Request, body: RenterKeyFingerprintIn
) -> dict[str, str]:
    """Record an AIuditor / IR key fingerprint for the next hm_gw_ ticket pull.

    Distinct from renter fingerprints. IR classify binds this set only.
    """

    tenant_id = require_key_registry_tenant(request)
    fingerprint = _store(request).publish_ir_key_fingerprint(tenant_id, body.fingerprint)
    return {"fingerprint": fingerprint}


@router.post(
    "/internal/renter-key-fingerprints/revoke",
    include_in_schema=False,
    status_code=status.HTTP_200_OK,
)
async def revoke_renter_key_fingerprint(
    request: Request, body: RenterKeyFingerprintIn
) -> dict[str, str]:
    """Drop a renter fingerprint so the next hm_gw_ pull stops honoring it."""

    tenant_id = require_key_registry_tenant(request)
    fingerprint = _store(request).revoke_renter_key_fingerprint(
        tenant_id, body.fingerprint
    )
    return {"fingerprint": fingerprint}


@router.post(
    "/internal/ir-key-fingerprints/revoke",
    include_in_schema=False,
    status_code=status.HTTP_200_OK,
)
async def revoke_ir_key_fingerprint(
    request: Request, body: RenterKeyFingerprintIn
) -> dict[str, str]:
    """Drop an IR fingerprint. Same shape as the renter revoke."""

    tenant_id = require_key_registry_tenant(request)
    fingerprint = _store(request).revoke_ir_key_fingerprint(tenant_id, body.fingerprint)
    return {"fingerprint": fingerprint}


@router.get(
    "/internal/renter-key-index",
    include_in_schema=False,
    response_model=RenterKeyIndex,
)
async def renter_key_index(request: Request) -> RenterKeyIndex:
    """Fingerprint to tenant for every published key.

    hm_gw_ ticket pulls are per tenant. This index is how the door learns
    which renter tenants to pull when the only credential is a bearer key.
    No X-Tenant-ID. Keys stay tenant-owned; rows have no lease id.
    """

    from asyncio import to_thread
    from hypermesh_service.service_access import require_service

    await to_thread(require_service, request, "svc-gateway", "plane", "plane.gateway.index")
    keys: list[RenterKeyIndexEntry] = []
    from hypermesh_service.api_keys import gateway_index
    legacy, scoped_keys = gateway_index(request, _store(request))
    for tenant_id, fingerprint, kind in legacy:
        filed: Literal["renter", "ir"] = "ir" if kind == "ir" else "renter"
        keys.append(
            RenterKeyIndexEntry(
                fingerprint=fingerprint, tenant_id=tenant_id, kind=filed
            )
        )
    return RenterKeyIndex(keys=keys, organization_keys=scoped_keys)


@router.get(
    "/internal/pool-prices",
    include_in_schema=False,
    response_model=list[LatestPoolPrice],
)
async def internal_latest_pool_prices(request: Request) -> list[LatestPoolPrice]:
    """Latest published pool quote. Internal token. Not a public catalog price.

    Degraded rounds and non-positive cents are omitted. Offers and checkout
    do not read this yet.
    """

    require_internal_settle(request)
    tenant_id = require_tenant_id(request)
    return latest_pool_prices(_store(request), tenant_id)


@router.get(
    "/internal/mapped-lease",
    include_in_schema=False,
    response_model=MappedLeaseView,
)
async def internal_mapped_lease(request: Request) -> MappedLeaseView:
    """Active lease a tenant key maps to with no model override.

    paid and starting are upcoming and are not returned. Several active
    leases resolve to the most recently activated. None is an empty view.
    """

    tenant_id = require_key_registry_tenant(request)
    from hypermesh_service.mapped_lease import leases_for_tenant, mapped_lease_view

    return mapped_lease_view(leases_for_tenant(_store(request), tenant_id))
