"""Durable owner-requested software changes, separate from workload dispatch."""
from datetime import UTC, datetime, timedelta
from typing import Literal
import uuid

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select

from hypermesh_service.device_access import require_device_owner
from hypermesh_service.machine_identity import identity_session
from hypermesh_service.models import HypermeshDevice, HypermeshSoftwareCommand

router = APIRouter(prefix="/hypermesh", tags=["host-software"])
SHA = r"^[a-f0-9]{64}$"


class SoftwareChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["update", "revert"]
    expected_sha256: str = Field(pattern=SHA)
    target_sha256: str = Field(pattern=SHA)
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def different_target(self):
        if self.expected_sha256 == self.target_sha256:
            raise ValueError("Target must differ from installed binary")
        return self


class SoftwareRequest(SoftwareChange):
    request_id: uuid.UUID


class SoftwareResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device_id: uuid.UUID
    request_id: uuid.UUID
    outcome: Literal["applied", "failed"]
    running_sha256: str = Field(pattern=SHA)
    reason: Literal["healthy", "expired", "installed-binary-changed", "target-unavailable", "activation-failed", "rolled-back"]


def view(row):
    return {
        "request_id": row.id, "device_id": row.device_id,
        "action": row.action, "expected_sha256": row.expected_sha256,
        "target_sha256": row.target_sha256, "expires_at": row.expires_at,
        "status": row.status, "running_sha256": row.running_sha256, "reason": row.reason,
    }


async def locked_device(session, tenant, device):
    row = await session.scalar(select(HypermeshDevice).where(
        HypermeshDevice.tenant_id == tenant, HypermeshDevice.id == device,
    ).with_for_update())
    if row is None or row.archived_at is not None or not row.enrolled:
        raise HTTPException(409, "Host must be enrolled and active")
    return row


@router.post("/devices/{device_id}/software")
async def request_software(request: Request, device_id: uuid.UUID, body: SoftwareRequest):
    from hypermesh_service.interfaces.api.routes import _store
    tenant, writer, _ = await require_device_owner(request, _store(request), device_id)
    async with identity_session(tenant, write=True) as session:
        device = await locked_device(session, tenant, device_id)
        writer.require(device.host_org_id)
        return await queue_software(session, tenant, device_id, body)


async def queue_software(session, tenant, device_id, body):
    """Queue the existing signed software command while holding the device row."""
    now = datetime.now(UTC)
    old = await session.scalar(select(HypermeshSoftwareCommand).where(
        HypermeshSoftwareCommand.tenant_id == tenant, HypermeshSoftwareCommand.id == body.request_id,
    ))
    if old is not None:
        if old.device_id != device_id or any(getattr(old, k) != getattr(body, k) for k in (
            "action", "expected_sha256", "target_sha256", "expires_at",
        )):
            raise HTTPException(409, "Request ID already used with different parameters")
        return view(old)
    if not now < body.expires_at <= now + timedelta(hours=24):
        raise HTTPException(422, "Expiry must be within the next 24 hours")
    pending = await session.scalar(select(HypermeshSoftwareCommand).where(
        HypermeshSoftwareCommand.tenant_id == tenant,
        HypermeshSoftwareCommand.device_id == device_id,
        HypermeshSoftwareCommand.status == "pending",
    ).with_for_update())
    if pending is not None:
        # A disconnected host may already be activating this request. Never
        # replace even an expired command until its outcome is reconciled.
        raise HTTPException(409, "Another software request awaits reconciliation")
    row = HypermeshSoftwareCommand(id=body.request_id, tenant_id=tenant,
        device_id=device_id, action=body.action, expected_sha256=body.expected_sha256,
        target_sha256=body.target_sha256, expires_at=body.expires_at,
        created_at=now, status="pending")
    session.add(row)
    await session.flush()
    return view(row)


@router.get("/devices/{device_id}/software/{request_id}")
async def software_status(request: Request, device_id: uuid.UUID, request_id: uuid.UUID):
    from hypermesh_service.interfaces.api.routes import _store
    tenant, _, _ = await require_device_owner(request, _store(request), device_id)
    async with identity_session(tenant, write=False) as session:
        row = await session.scalar(select(HypermeshSoftwareCommand).where(
            HypermeshSoftwareCommand.tenant_id == tenant,
            HypermeshSoftwareCommand.device_id == device_id,
            HypermeshSoftwareCommand.id == request_id,
        ))
        if row is None:
            raise HTTPException(404, "Software request not found")
        return view(row)


@router.get("/agent/software")
async def next_software(request: Request, device_id: uuid.UUID):
    from hypermesh_service.interfaces.api.routes import _store, _require_device_auth
    device = await _require_device_auth(request, _store(request), device_id)
    async with identity_session(device.tenant_id, write=False) as session:
        row = await session.scalar(select(HypermeshSoftwareCommand).where(
            HypermeshSoftwareCommand.tenant_id == device.tenant_id,
            HypermeshSoftwareCommand.device_id == device_id,
            HypermeshSoftwareCommand.status == "pending",
        ).order_by(HypermeshSoftwareCommand.created_at).limit(1))
        return view(row) if row is not None else Response(status_code=204)


@router.post("/agent/software/result")
async def software_result(request: Request, body: SoftwareResult):
    from hypermesh_service.interfaces.api.routes import _store, _require_device_auth
    device = await _require_device_auth(request, _store(request), body.device_id)
    async with identity_session(device.tenant_id, write=True) as session:
        row = await session.scalar(select(HypermeshSoftwareCommand).where(
            HypermeshSoftwareCommand.tenant_id == device.tenant_id,
            HypermeshSoftwareCommand.device_id == device.id,
            HypermeshSoftwareCommand.id == body.request_id,
        ).with_for_update())
        if row is None:
            raise HTTPException(404, "Software request not found")
        if body.outcome == "applied" and (body.running_sha256 != row.target_sha256 or body.reason != "healthy"):
            raise HTTPException(409, "Applied result must identify the healthy target binary")
        if body.outcome == "failed" and body.reason == "healthy":
            raise HTTPException(422, "Failed result cannot be healthy")
        if row.status != "pending":
            if (row.status, row.running_sha256, row.reason) != (body.outcome, body.running_sha256, body.reason):
                raise HTTPException(409, "Software result already finalized")
            return view(row)
        row.status, row.running_sha256, row.reason = body.outcome, body.running_sha256, body.reason
        row.completed_at = datetime.now(UTC)
        await session.flush()
        return view(row)
