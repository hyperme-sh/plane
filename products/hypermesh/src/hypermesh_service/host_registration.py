"""Owner-approved registration of a real installation, with durable retry.

Native credentials cannot approve the browser confirmation. Every operation
rechecks the verified subject's durable host organization and active membership.
The client persists fresh keys before creating a request; only hashes/public
keys cross this API, so retry never requires returning or rotating a secret.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from controlplane_api.config import settings
from controlplane_tenancy.db_session import get_session_maker
from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
from controlplane_identity.security.tenant_session_jwt import (
    try_decode_host_setup_session,
    try_decode_tenant_session_jwt,
)
from hypermesh_service.certification_shape import BRONZE_GENERIC_CLASS
from hypermesh_service.identity_authority import load_host_member, subject_banned, tenant_is_active
from hypermesh_service.models import (
    HostOrganizationBinding,
    HypermeshDevice,
    HypermeshHardwareClass,
    HypermeshHostRegistration,
)
from controlplane_events.envelope import ControlPlaneEventEnvelope
from controlplane_events.outbox import enqueue
from hypermesh_service.events import DEVICE_ENROLLED_V1
from hypermesh_service.experimental_classes import (
    DARWIN_LAB_CLASS_ID, HALO_VULKAN_CLASS_ID, require_experimental_admission,
)
from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID
from hypermesh_service.scoped_enrollment import SERIAL_PREFIX as MANAGED_FLEET_SERIAL
from hypermesh_service.site_auth import bearer_secret
from hypermesh_service.tenant import require_tenant_id

router = APIRouter(prefix="/hypermesh/host-registrations", tags=["host-registration"])
# Keep deployed installers working while the dedicated device client rolls out.
SETUP_CLIENTS = ("hypermesh-host-setup", "hypermesh-native")
BROWSER_CLIENT = "controlplane-frontend"
REQUEST_LIFETIME = timedelta(minutes=15)


class HardwareReport(BaseModel):
    """Installer evidence, never an assertion of platform certification."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    profile: str = Field(min_length=1, max_length=64)
    architecture: Literal["arm64", "amd64"]
    cpu: str = Field(min_length=1, max_length=128)
    gpu: str = Field(min_length=1, max_length=128)
    system_memory_bytes: int = Field(ge=1, le=2**60)
    model_memory_bytes: int = Field(ge=1, le=2**60)


def require_registration_hardware(class_id: str, hardware: HardwareReport) -> None:
    """Check experimental report consistency; reports do not prove physical hardware."""
    require_experimental_admission(class_id)
    if class_id != DARWIN_LAB_CLASS_ID:
        return
    gpu = hardware.gpu.casefold()
    if (
        hardware.profile != "apple-silicon"
        or hardware.architecture != "arm64"
        or re.fullmatch(r"Apple M[1-9][0-9]*(?: (?:Pro|Max|Ultra))?", hardware.cpu, re.IGNORECASE) is None
        or gpu not in {hardware.cpu.casefold(), "metal accelerator"}
        or hardware.model_memory_bytes > hardware.system_memory_bytes
    ):
        raise HTTPException(409, "Experimental Darwin class requires an apple-silicon arm64 report, "
                            "Apple M-series CPU, Apple/Metal GPU and model memory within system memory")


class RegistrationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    request_id: uuid.UUID
    host_name: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
    class_id: str = Field(min_length=1, max_length=64)
    hardware: HardwareReport
    # Older installers sent this preference. Registration always starts inactive.
    pause_selling: bool = Field(default=False, strict=True, deprecated=True)
    wg_public_key: str = Field(min_length=44, max_length=44)
    device_secret_hash: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)
    credential_prefix: str = Field(min_length=8, max_length=8, pattern=r"^[A-Za-z0-9_-]+$")

    @field_validator("wg_public_key")
    @classmethod
    def public_key(cls, value: str) -> str:
        try:
            raw = base64.b64decode(value, validate=True)
        except ValueError:
            raise ValueError("WireGuard public key must be canonical base64") from None
        if len(raw) != 32 or not any(raw) or base64.b64encode(raw).decode("ascii") != value:
            raise ValueError("WireGuard public key must contain 32 nonzero key bytes")
        return value


class RegistrationDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "deny"]


def principal(request: Request, clients: tuple[str, ...]) -> tuple[uuid.UUID, dict]:
    token = bearer_secret(request)
    setup = try_decode_host_setup_session(token)
    claims = setup or try_decode_tenant_session_jwt(token)
    if not claims or not str(claims.get("sub") or "").strip():
        raise HTTPException(401, "Sign in and select a tenant to register a host")
    if claims.get("azp") not in clients or claims.get("hypermesh_smoke") is True:
        raise HTTPException(403, "This client cannot perform this registration operation")
    if setup:
        try:
            tenant_id = uuid.UUID(claims["tenant_id"])
            header = request.headers.get("X-Tenant-ID")
            if header and uuid.UUID(header) != tenant_id:
                raise HTTPException(403, "Registration tenant does not match the session")
        except (ValueError, TypeError, KeyError) as exc:
            raise HTTPException(400, "Invalid setup tenant") from exc
    else:
        tenant_id = require_tenant_id(request)
    # require_tenant_id also accepts internal credentials on other doors. Bind
    # this door independently to the verified tenant-session claim.
    if str(tenant_id) != str(claims.get("tenant_id")):
        raise HTTPException(403, "Registration tenant does not match the session")
    return tenant_id, claims


async def owner(session, tenant_id: uuid.UUID, claims: dict, *, resolved=None, expected_member_id=None) -> uuid.UUID:
    active = await tenant_is_active(session, tenant_id, claims=claims)
    binding = await session.scalar(select(HostOrganizationBinding).where(
        HostOrganizationBinding.tenant_id == tenant_id,
        HostOrganizationBinding.keycloak_sub == claims["sub"],
    ))
    member = await load_host_member(
        session, tenant_id, email=str(claims.get("email") or ""),
        keycloak_sub=claims["sub"],
    )
    if not active or binding is None or member is None or not member.is_active:
        raise HTTPException(403, "An active host membership is required; complete the host grant")
    if expected_member_id is not None and str(member.id) != expected_member_id:
        raise HTTPException(403, "Original host membership is no longer available")
    if member.keycloak_sub and member.keycloak_sub != claims["sub"]:
        raise HTTPException(403, "Host membership does not match this identity")
    if not member.host_group:
        raise HTTPException(403, "Active host group membership is required")
    user_ids = [member.id]
    try:
        user_ids.append(uuid.UUID(claims["sub"]))
    except ValueError:
        pass
    banned = await subject_banned(
        session, tenant_id, users=user_ids, groups=member.group_ids,
        registration_org=binding.organization_id,
    )
    if banned:
        raise HTTPException(403, "Host registration is blocked by an active ban")
    if resolved is not None:
        resolved.update({"id": str(member.id), "email": member.email})
    return binding.organization_id


@asynccontextmanager
async def transaction(request: Request, clients: tuple[str, ...], *, resolved=None):
    tenant_id, claims = principal(request, clients)
    # Own the transaction: a commit failure must never be converted to success
    # by the general request middleware.
    async with get_session_maker()() as session:
        try:
            await set_current_tenant_id_guc(session, tenant_id)
            org_id = await owner(session, tenant_id, claims, resolved=resolved)
            yield session, tenant_id, claims["sub"], org_id
            await session.commit()
        except IntegrityError:
            await session.rollback()
            raise HTTPException(409, "Registration conflicts with an existing host name or key; "
                                "use fresh keys for a new installation") from None
        except SQLAlchemyError:
            await session.rollback()
            raise HTTPException(503, "Registration could not be saved; retry the same request") from None
        except Exception:
            await session.rollback()
            raise


async def owned_request(session, request_id, tenant_id, subject, org_id):
    row = await session.scalar(select(HypermeshHostRegistration).where(
        HypermeshHostRegistration.id == request_id,
        HypermeshHostRegistration.tenant_id == tenant_id,
        HypermeshHostRegistration.owner_sub == subject,
        HypermeshHostRegistration.host_org_id == org_id,
    ).with_for_update())
    if row is None:
        raise HTTPException(404, "Host registration not found for this account and tenant")
    return row


async def public_state(session, row) -> dict:
    state = row.state
    if row.device_id is not None:
        device = await session.scalar(select(HypermeshDevice).where(
            HypermeshDevice.id == row.device_id, HypermeshDevice.tenant_id == row.tenant_id,
        ).with_for_update())
        if device is None or device.archived_at is not None or not device.enrolled:
            state = "retired"
    elif state in ("pending", "approved") and row.expires_at <= datetime.now(UTC):
        state = "expired"
    body = row.request
    return {
        "request_id": str(row.id), "tenant_id": str(row.tenant_id), "state": state,
        "host_name": body["host_name"], "class_id": body["class_id"],
        "hardware": body["hardware"],
        "key_fingerprint": hashlib.sha256(base64.b64decode(body["wg_public_key"])).hexdigest(),
        "expires_at": row.expires_at.isoformat(),
        "device_id": str(row.device_id) if row.device_id else None,
        "approval_path": f"/dashboard/hypermesh/host/approve/{row.id}",
        "next_action": {
            "pending": "Approve this installation in the dashboard before the request expires.",
            "approved": "Return to the installer to finish registration.",
            "denied": "Registration denied. Start a new request only if you intend to register this host.",
            "expired": "Sign in again and start a new registration request.",
            "completed": "Host registered. Finish preflight and certification before offering it for rent.",
            "retired": "Host retired. Reinstall with a new request and fresh keys; this identity cannot be revived.",
        }[state],
    }


def require_halo_registration(tenant_id, org_id, host_name, hardware) -> None:
    processor = {
        "halo395-1": (r"Ryzen AI Max\+ 395\b", 112),
        "halo495-1": (r"Ryzen AI Max\+ PRO 495\b", 172),
    }.get(host_name.casefold())
    if (
        processor is None or tenant_id != MARKETPLACE_TENANT_ID
        or str(org_id) != os.environ.get("HYPERMESH_HALO_VULKAN_TEST_ORG_ID")
        or hardware.architecture != "amd64"
        or re.search(processor[0], hardware.cpu, re.IGNORECASE) is None
        or hardware.system_memory_bytes < processor[1] * 2**30
        or hardware.model_memory_bytes > hardware.system_memory_bytes
    ):
        raise HTTPException(409, "Halo Vulkan requires a declared TEST host registration")


def registration_terms(request: Request) -> dict[str, str] | None:
    headers = request.headers
    version = headers.get("x-host-terms-version")
    digest = headers.get("x-host-terms-sha256")
    timestamp = headers.get("x-host-terms-accepted-at")
    if version is None and digest is None and timestamp is None:
        return None
    try:
        accepted = datetime.fromisoformat(timestamp or "")
    except ValueError:
        raise HTTPException(422, "Invalid Host Terms acceptance") from None
    if (
        not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", version or "")
        or not re.fullmatch(r"[a-f0-9]{64}", digest or "")
        or accepted.utcoffset() != timedelta(0)
        or accepted > datetime.now(UTC)
        or accepted == datetime.min.replace(tzinfo=UTC)
    ):
        raise HTTPException(422, "Invalid Host Terms acceptance")
    return {"terms_version": version, "terms_sha256": digest, "accepted_at": timestamp}


@router.post("")
async def create_registration(request: Request, body: RegistrationCreate, response: Response):
    response.headers["Cache-Control"] = "no-store"
    resolved = {}
    async with transaction(request, SETUP_CLIENTS, resolved=resolved) as (session, tid, sub, org):
        require_registration_hardware(body.class_id, body.hardware)
        if body.class_id == HALO_VULKAN_CLASS_ID:
            require_halo_registration(tid, org, body.host_name, body.hardware)
        payload = body.model_dump(mode="json", exclude={"request_id", "pause_selling"})
        acceptance = registration_terms(request)
        metadata = {"_owner_membership": resolved}
        if acceptance is not None:
            metadata["_terms_acceptance"] = acceptance
        now = datetime.now(UTC)
        await session.execute(insert(HypermeshHostRegistration).values(
            id=body.request_id, tenant_id=tid, owner_sub=sub, host_org_id=org,
            request={**payload, **metadata}, state="pending", created_at=now,
            expires_at=now + REQUEST_LIFETIME,
        ).on_conflict_do_nothing(index_elements=["id"]))
        row = await owned_request(session, body.request_id, tid, sub, org)
        previous_payload = {k: v for k, v in row.request.items()
                            if k not in {"_owner_membership", "_terms_acceptance", "pause_selling"}}
        if previous_payload != payload:
            raise HTTPException(409, "Registration request is immutable; retry with its original keys and hardware")
        # An authenticated retry can fill this binding for pre-upgrade requests.
        if "_owner_membership" not in row.request:
            row.request = {**row.request, "_owner_membership": resolved}
        if acceptance is not None:
            previous = row.request.get("_terms_acceptance")
            if previous is not None and previous != acceptance:
                raise HTTPException(409, "Host Terms acceptance differs from the original registration")
            if previous is None and row.state in {"pending", "approved"}:
                row.request = {**row.request, "_terms_acceptance": acceptance}
        return await public_state(session, row)


class RegistrationInboxEntry(BaseModel):
    request_id: uuid.UUID
    host_name: str
    state: Literal["pending", "approved"]
    expires_at: datetime


@router.get("", response_model=list[RegistrationInboxEntry])
async def registration_inbox(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    async with transaction(request, (BROWSER_CLIENT,)) as (session, tenant_id, subject, org_id):
        rows = (await session.scalars(
            select(HypermeshHostRegistration).where(
                HypermeshHostRegistration.tenant_id == tenant_id,
                HypermeshHostRegistration.owner_sub == subject,
                HypermeshHostRegistration.host_org_id == org_id,
                HypermeshHostRegistration.state.in_(("pending", "approved")),
                HypermeshHostRegistration.expires_at > datetime.now(UTC),
            ).order_by(HypermeshHostRegistration.created_at.desc(), HypermeshHostRegistration.id)
            .limit(50),
        )).all()
        return [
            RegistrationInboxEntry(request_id=row.id, host_name=row.request["host_name"],
                                   state=row.state, expires_at=row.expires_at)
            for row in rows
        ]


@router.get("/{request_id}")
async def read_registration(request: Request, request_id: uuid.UUID, response: Response):
    response.headers["Cache-Control"] = "no-store"
    async with transaction(request, (*SETUP_CLIENTS, BROWSER_CLIENT)) as (session, tid, sub, org):
        row = await owned_request(session, request_id, tid, sub, org)
        return await public_state(session, row)


@router.post("/{request_id}/decision")
async def decide_registration(
    request: Request, request_id: uuid.UUID, body: RegistrationDecision, response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    async with transaction(request, (BROWSER_CLIENT,)) as (session, tid, sub, org):
        row = await owned_request(session, request_id, tid, sub, org)
        current = await public_state(session, row)
        desired = "approved" if body.decision == "approve" else "denied"
        if current["state"] == desired:
            return current
        if current["state"] != "pending":
            raise HTTPException(409, current["next_action"])
        row.state = desired
        row.decided_at = datetime.now(UTC)
        return await public_state(session, row)


async def replaced_install(session, tid, sub, org, host_name):
    """Active install this owner replaces by registering the same host name.

    Same owner means the same host organization and, when the old install
    came from a browser registration, the same account. Another owner's host
    is never replaced; the name conflict stays a 409.
    """
    device = await session.scalar(select(HypermeshDevice).where(
        HypermeshDevice.tenant_id == tid,
        HypermeshDevice.host_name == host_name,
        HypermeshDevice.archived_at.is_(None),
        HypermeshDevice.enrolled.is_(True),
    ))
    if device is None or device.host_org_id != org:
        return None
    if device.serial.startswith(MANAGED_FLEET_SERIAL):
        raise HTTPException(409, "Host name belongs to a managed fleet enrollment")
    registered_by = await session.scalar(select(HypermeshHostRegistration.owner_sub).where(
        HypermeshHostRegistration.tenant_id == tid,
        HypermeshHostRegistration.device_id == device.id,
    ))
    if registered_by is not None and registered_by != sub:
        return None
    return device.id


async def retire_replaced_install(request: Request, tid, device_id, actor: str) -> None:
    # Full host retirement: leases, tunnels, device credential and the AIuditor
    # signing key, credentials and host connections.
    from hypermesh_service.interfaces.api.routes import _payment, _store, retire_replaced

    await retire_replaced(_store(request), tid, device_id, payment=_payment(request), actor=actor)


@router.post("/{request_id}/complete")
async def complete_registration(request: Request, request_id: uuid.UUID, response: Response):
    response.headers["Cache-Control"] = "no-store"
    replaced = None
    for _ in range(2):
        if replaced is not None:
            await retire_replaced_install(request, *replaced)
        result, replaced, created = await complete_once(request, request_id)
        if replaced is None:
            if created:
                from hypermesh_service.enrollment_guard import note_enrollment
                from hypermesh_service.interfaces.api.routes import _store

                note_enrollment(_store(request))
            # Already complete: this retry did not change enrollment. Do not
            # write the marker. A count taken before the marker lock can raise
            # it again after a concurrent de-enrollment lowered it.
            return result
    raise HTTPException(409, "Host name is still enrolled; retry the same request")


async def complete_once(request: Request, request_id: uuid.UUID):
    async with transaction(request, SETUP_CLIENTS) as (session, tid, sub, org):
        row = await owned_request(session, request_id, tid, sub, org)
        current = await public_state(session, row)
        if current["state"] == "completed":
            return current, None, False
        if current["state"] == "retired":
            raise HTTPException(410, current["next_action"])
        if current["state"] != "approved":
            raise HTTPException(409, current["next_action"])
        body = row.request
        try:
            hardware = HardwareReport.model_validate(body["hardware"])
        except ValidationError:
            raise HTTPException(409, "Stored hardware report is invalid; start a new registration") from None
        require_registration_hardware(body["class_id"], hardware)
        if body["class_id"] == HALO_VULKAN_CLASS_ID:
            require_halo_registration(tid, org, body["host_name"], hardware)
        klass = await session.scalar(select(HypermeshHardwareClass).where(
            HypermeshHardwareClass.tenant_id == tid,
            HypermeshHardwareClass.class_id == body["class_id"],
        ))
        if klass is None and body["class_id"] not in {DARWIN_LAB_CLASS_ID, HALO_VULKAN_CLASS_ID}:
            # This class only stores enrollment. No public capacity or supported
            # benchmark is implied by accepting the hardware report.
            await session.execute(insert(HypermeshHardwareClass).values(
                tenant_id=tid, class_id=BRONZE_GENERIC_CLASS, vendor="generic",
                sku="Bronze host", module="generic", memory_gb=0, public_sku=False,
                path_b_suite_id="", hourly_rate_cents=0,
            ).on_conflict_do_nothing(index_elements=["tenant_id", "class_id"]))
            klass = await session.scalar(select(HypermeshHardwareClass).where(
                HypermeshHardwareClass.tenant_id == tid,
                HypermeshHardwareClass.class_id == BRONZE_GENERIC_CLASS,
            ))
        if klass is None:
            raise HTTPException(409, "Hardware class is no longer available")
        # Reject a replacement that cannot complete before retiring anything.
        if await session.scalar(select(HypermeshDevice.id).where(
            HypermeshDevice.wg_public_key == body["wg_public_key"],
        ).limit(1)) is not None:
            raise HTTPException(409, "Registration conflicts with an existing host name or key; "
                                "use fresh keys for a new installation")
        previous = await replaced_install(session, tid, sub, org, body["host_name"])
        if previous is not None:
            # Retire outside this transaction, then complete on a fresh one.
            return None, (tid, previous, f"session:{sub}"), False
        device_id = uuid.uuid4()
        # Hardware report is evidence only. No fabricated hardware intake acceptance,
        # certification, live model, selling posture or enrollment token.
        device = HypermeshDevice(
            id=device_id, tenant_id=tid, class_id=klass.class_id, host_org_id=org,
            host_name=body["host_name"], serial=f"installation:{row.id}",
            path_a={"sku": klass.sku, "vendor": klass.vendor, "module": klass.module,
                    "intake_result": "accepted" if klass.class_id == BRONZE_GENERIC_CLASS else "pending", "identity": str(row.id)},
            path_b_state="uncertified", loaded_instance_state="none",
            enrolled=True, sell_state="n/a", role="host", host_type="model",
            lab=False, created_at=datetime.now(UTC),
            wg_public_key=body["wg_public_key"],
            device_secret_hash=body["device_secret_hash"],
            credential_prefix=body["credential_prefix"],
        )
        session.add(device)
        await session.flush()  # global WG and active-name uniqueness, before cache/events
        row.state = "completed"
        row.device_id = device_id
        event = ControlPlaneEventEnvelope(
            event_type=DEVICE_ENROLLED_V1, service="hypermesh", tenant_id=tid,
            correlation_id=str(row.id),
            payload={"device_id": str(device_id), "tenant_id": str(tid), "class_id": klass.class_id,
                     "host_org_id": str(org), "serial": device.serial,
                     "path_a_sku": klass.sku, "path_a_identity": str(row.id),
                     "enroll_token_prefix": None, "role": "host"},
        )
        await session.run_sync(lambda sync_session: enqueue(sync_session, event, event_id=row.id))
        # Device, event and completed request commit together. devices_for()
        # reloads committed rows, including on other serving replicas.
        return await public_state(session, row), None, True
