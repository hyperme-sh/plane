"""Device-authenticated onboarding checks and an explicit one-shot heartbeat.

Neither operation creates certification jobs or grants activation authority.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import uuid
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, select, update
from sqlalchemy.exc import SQLAlchemyError

from controlplane_tenancy.db_session import get_session_maker
from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
from hypermesh_service.models import (
    HypermeshDevice,
    HypermeshHardwareClass,
    HypermeshHostRegistration,
)
from hypermesh_service.identity_authority import subject_banned, tenant_is_active
from hypermesh_service.program_client import HttpProgramClient
from hypermesh_service.site_auth import bearer_secret
from hypermesh_service.tenant import require_tenant_id

from hypermesh_service.domain.models import placement_blocked

router = APIRouter(prefix="/hypermesh/agent/onboarding", tags=["host-onboarding"])
PROTOCOL = "hypermesh-host-onboarding"
VERSION = 1
CAPABILITIES = ["device_identity_v1", "readiness_snapshot_v1", "aiuditor_program_v1",
                "onboarding_heartbeat_v1", "onboarding_tunnel_v1"]
SECRET = re.compile(r"^(?:hm_dev_[A-Za-z0-9_-]{32,}|hm_msi_[0-9a-f-]{36}\.[A-Za-z0-9_-]{43})$")


class OnboardingCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    protocol_version: Literal[1]
    request_id: uuid.UUID
    device_id: uuid.UUID
    nonce: str = Field(pattern=r"^[0-9a-f]{64}$")


def snapshot(device, registration, class_available: bool, body: OnboardingCheck) -> dict:
    """Return only bounded public state. Never return hashes, keys or raw errors."""
    original = registration.request
    registered_name = original.get("host_name")
    key = device.wg_public_key or ""
    try:
        raw = base64.b64decode(key, validate=True)
    except ValueError:
        raw = b""
    if (len(raw) != 32 or not any(raw)
            or base64.b64encode(raw).decode() != key
            or not hmac.compare_digest(key, str(original.get("wg_public_key") or ""))
            or device.host_org_id != registration.host_org_id
            or not isinstance(registered_name, str)
            or not device.host_name
            or device.host_name.lower() != registered_name.lower()
            or device.class_id != original.get("class_id")
            or not hmac.compare_digest(device.device_secret_hash or "",
                                       str(original.get("device_secret_hash") or ""))):
        raise HTTPException(409, "Saved host identity no longer matches its registration")
    path_a = (device.path_a or {}).get("intake_result")
    if path_a not in ("accepted", "pending", "rejected"):
        path_a = "unknown"
    path_b = device.path_b_state
    if path_b not in ("green", "uncertified", "suspended"):
        path_b = "unknown"
    sell = "draining" if placement_blocked(device) else device.sell_state
    if sell not in ("paused", "selling", "draining", "off", "n/a"):
        sell = "unknown"
    return {
        "protocol": PROTOCOL, "protocol_version": VERSION,
        "capabilities": CAPABILITIES,
        "nonce": body.nonce, "checked_at": datetime.now(UTC).isoformat(),
        "tenant_id": str(device.tenant_id), "request_id": str(registration.id),
        "device_id": str(device.id), "host_name": registered_name,
        "class_id": device.class_id, "class_available": class_available,
        "key_fingerprint": hashlib.sha256(raw).hexdigest(),
        "path_a_state": path_a, "path_b_state": path_b,
        "sell_state": sell,
        # A read must never make an offline host look alive.
        "last_heartbeat_at": (device.last_heartbeat_at.isoformat()
                              if device.last_heartbeat_at else None),
        "activation_allowed": False, "selling_allowed": False,
        "tunnel_verified": False,
    }


async def authenticated_snapshot(session, tenant_id, digest, body, *, lock=False, allow_bootstrap=False):
    """Fresh authority; lock host and owner tenant rows in the caller transaction."""
    machine = bool(digest and digest.startswith("msi:"))
    stmt = (select(HypermeshDevice, HypermeshHostRegistration,
               HypermeshHardwareClass.id)
        .join(HypermeshHostRegistration, and_(
            HypermeshHostRegistration.device_id == HypermeshDevice.id,
            HypermeshHostRegistration.tenant_id == HypermeshDevice.tenant_id,
        ))
        .outerjoin(HypermeshHardwareClass, and_(
            HypermeshHardwareClass.tenant_id == HypermeshDevice.tenant_id,
            HypermeshHardwareClass.class_id == HypermeshDevice.class_id,
        ))
        .where(
            HypermeshDevice.tenant_id == tenant_id,
            HypermeshDevice.id == body.device_id,
            (HypermeshDevice.device_secret_hash == digest) if not machine else True,
            HypermeshHostRegistration.id == body.request_id,
            HypermeshHostRegistration.state == "completed",
        )
    )
    if lock:
        stmt = stmt.with_for_update(of=(HypermeshDevice, HypermeshHostRegistration))
    result = await session.execute(stmt.execution_options(populate_existing=True))
    row = result.one_or_none()
    if row is None:
        raise HTTPException(401, "Invalid device registration credential")
    device, registration, class_id = row
    active = await tenant_is_active(session, tenant_id, lock=lock)
    if active is None:
        raise HTTPException(401, "Invalid device registration credential")
    from hypermesh_service.machine_identity import access_allowed
    identity = getattr(registration, "machine_identity", None)
    if machine:
        if not await access_allowed(tenant_id, device.id, registration.id, digest[4:]):
            raise HTTPException(401, "Machine token expired or revoked")
    elif identity and not allow_bootstrap:
        raise HTTPException(401, "Use the registered machine signing identity")
    if not active:
        raise HTTPException(403, "Tenant is inactive")
    if device.archived_at is not None or not device.enrolled:
        raise HTTPException(410, "Host retired; a fresh installation is required")
    if device.role != "host" or device.host_type != "model":
        raise HTTPException(403, "This onboarding protocol requires a model host")
    banned = await subject_banned(session, tenant_id, devices=(device.id,))
    if banned:
        raise HTTPException(403, "Host is banned")
    return device, snapshot(device, registration, class_id is not None, body)


@router.post("/check")
async def check_onboarding(request: Request, body: OnboardingCheck, response: Response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["Vary"] = "Authorization, X-Tenant-ID"
    secret = bearer_secret(request)
    if secret is None or SECRET.fullmatch(secret) is None:
        raise HTTPException(401, "Registered device credential required")
    tenant_id = require_tenant_id(request)
    from hypermesh_service.machine_identity import token_digest
    digest = token_digest(secret)
    try:
        # Read fresh SQL state, not the replica's marketplace/device read cache.
        # This one snapshot binds the credential, tenant, device and completed
        # registration. The caller cannot choose another owner or organization.
        async with get_session_maker()() as session:
            await set_current_tenant_id_guc(session, tenant_id)
            _, result = await authenticated_snapshot(session, tenant_id, digest, body)
        # Authenticate and bind the device before any service hop. Release the
        # SQL session before awaiting network I/O; this check grants no authority.
        program = getattr(request.app.state, "program_client", None)
        result["aiuditor_program_state"] = (
            await program.onboarding_state(
                tenant_id=tenant_id, class_id=result["class_id"], nonce=body.nonce)
            if isinstance(program, HttpProgramClient) else "unconfigured"
        )
        return result
    except SQLAlchemyError:
        raise HTTPException(503, "Onboarding state unavailable; retry the check") from None


class OnboardingHeartbeat(OnboardingCheck):
    # PostgreSQL last_uptime_s is a signed 32-bit integer. Reject coercions too.
    uptime_s: int = Field(strict=True, ge=0, le=2**31 - 1)


@router.post("/heartbeat")
async def heartbeat_onboarding(request: Request, body: OnboardingHeartbeat, response: Response):
    # Validate device and strict AIuditor readiness before attempting any write.
    # This closes its read transaction before the bounded service probe.
    checked = await check_onboarding(request, body, response)
    if checked["aiuditor_program_state"] != "ready":
        return {**checked, "heartbeat_state": "blocked"}
    tenant_id = require_tenant_id(request)
    from hypermesh_service.machine_identity import token_digest
    digest = token_digest(bearer_secret(request))
    try:
        async with get_session_maker()() as session:
            try:
                await set_current_tenant_id_guc(session, tenant_id)
                device, current = await authenticated_snapshot(
                    session, tenant_id, digest, body, lock=True)
                # A pre-activation probe must not refresh an operational host,
                # bypass a hold, or represent a failed certification as healthy.
                if (not current["class_available"]
                        or current["class_id"] != checked["class_id"]
                        or current["path_a_state"] not in ("pending", "accepted")
                        or device.sell_state not in ("paused", "n/a", "selling")
                        or device.path_b_state != "uncertified"
                        or device.loaded_instance_state != "none"
                        or device.loaded_catalog_id is not None
                        or device.lab or placement_blocked(device)):
                    raise HTTPException(409, "Host is not eligible for an inactive onboarding heartbeat; "
                                        "review its dashboard state and holds")
                now = datetime.now(UTC)
                # Only these two fields may change. No write-through cache,
                # heartbeat job dispatcher, certification or sell-state mutation.
                await session.execute(update(HypermeshDevice).where(
                    HypermeshDevice.id == body.device_id,
                    HypermeshDevice.tenant_id == tenant_id,
                ).values(last_heartbeat_at=now, last_uptime_s=body.uptime_s))
                await session.commit()
                # Acknowledge only after durable SQL commit. Lost replies are safe:
                # retry records a new observation using the same saved identity.
                return {**current, "aiuditor_program_state": "ready",
                        "checked_at": now.isoformat(), "last_heartbeat_at": now.isoformat(),
                        "heartbeat_state": "recorded",
                        "heartbeat_recorded_at": now.isoformat(),
                        "heartbeat_uptime_s": body.uptime_s}
            except Exception:
                await session.rollback()
                raise
    except SQLAlchemyError:
        raise HTTPException(503, "Onboarding heartbeat could not be saved; retry with the same identity") from None
