"""Versioned local Host credential state. AIuditor verifies proofs and issues tokens."""
import os
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from hypermesh_service.ai_data import authority, transaction
from hypermesh_service.data_credentials import MACHINE_STATE
from hypermesh_service.private_data import result

router = APIRouter(prefix="/hypermesh/internal/aiuditor/{tenant}/machines",
                   dependencies=authority(MACHINE_STATE))
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Key = Annotated[str, Field(pattern=r"^[A-Za-z0-9+/]{43}=$")]
Timestamp = Annotated[int, Field(strict=True, ge=0, lt=2**63)]


class State(BaseModel):
    model_config = ConfigDict(extra="forbid")
    public_key: Key
    created_at: Timestamp
    previous_key: Key | None = None
    previous_until: Timestamp | None = None
    nonces: list[tuple[Digest, Timestamp]] = Field(max_length=128)
    tokens: list[tuple[Digest, Timestamp]] = Field(max_length=32)


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    registration_id: UUID
    revision: Timestamp
    state: State


def scope(tenant, device):
    if str(tenant) != os.getenv("PLANE_AIUDITOR_MACHINE_TENANT") or not device.int:
        raise HTTPException(403, "Machine scope differs")
    return {"tenant": tenant, "device": device}


@router.get("/{device}")
def read(request: Request, tenant: UUID, device: UUID):
    args = scope(tenant, device)
    with transaction(request, tenant) as db:
        row = db.execute(text("""
            SELECT registration_id, revision, revoked, state FROM aiuditor_host_state
             WHERE tenant_id=:tenant AND device_id=:device
        """), args).one_or_none()
    if row is None:
        return result(revision=0)
    return result(registration_id=str(row.registration_id), revision=row.revision,
                  revoked=row.revoked, state=row.state)


@router.put("/{device}")
def commit(request: Request, tenant: UUID, device: UUID, body: Change):
    args = dict(scope(tenant, device), registration=body.registration_id,
                revision=body.revision, state=body.state.model_dump_json(exclude_none=True))
    with transaction(request, tenant) as db:
        if body.revision == 0:
            query = """INSERT INTO aiuditor_host_state (tenant_id, device_id, registration_id, state)
                       VALUES (:tenant, :device, :registration, CAST(:state AS jsonb))
                       ON CONFLICT DO NOTHING RETURNING revision"""
        else:
            query = """UPDATE aiuditor_host_state SET state=CAST(:state AS jsonb), revision=revision+1
                       WHERE tenant_id=:tenant AND device_id=:device AND registration_id=:registration
                         AND revision=:revision AND NOT revoked RETURNING revision"""
        revision = db.scalar(text(query), args)
        if revision is None:
            raise HTTPException(409, "Machine registration changed")
    return result(revision=revision)


@router.post("/{device}/revoke")
def revoke(request: Request, tenant: UUID, device: UUID, registration: UUID | None = None):
    args = scope(tenant, device)
    with transaction(request, tenant) as db:
        # Serialize retirement with a concurrent first bind, including an absent row.
        db.execute(text("""
            INSERT INTO aiuditor_host_state (tenant_id, device_id, registration_id, state, revoked)
            VALUES (:tenant, :device, :registration, '{}', true) ON CONFLICT DO NOTHING
        """), dict(args, registration=registration or UUID(int=0)))
        current = db.scalar(text("""
            SELECT registration_id FROM aiuditor_host_state
             WHERE tenant_id=:tenant AND device_id=:device FOR UPDATE
        """), args)
        if current is not None:
            if registration is not None and current.int and current != registration:
                raise HTTPException(404, "Machine registration differs")
            db.execute(text("""
                UPDATE aiuditor_host_state SET revoked=true, state='{}', revision=revision+1
                 WHERE tenant_id=:tenant AND device_id=:device AND NOT revoked
            """), args)
    return result(revoked=current is not None)
