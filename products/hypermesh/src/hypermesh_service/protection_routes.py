"""Dedicated program-review door; unrelated host and service tokens cannot write."""
import os
import secrets
import uuid

from hypermesh_service.credential_guard import guard_credential
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError
from controlplane_tenancy.db_session import get_session_maker
from hypermesh_service.protection_registry import ApprovalInput, ProtectionBinding, approve, approved_modes, revoke

router = APIRouter(prefix="/hypermesh/internal/protection", tags=["hypermesh-protection-review"])


class ApprovalCommand(ApprovalInput):
    tenant_id: uuid.UUID


class LookupCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: uuid.UUID
    device_id: uuid.UUID
    binding: ProtectionBinding


class RevokeCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: uuid.UUID
    reason: str = Field(min_length=1, max_length=256)


def reviewer(token: str | None) -> uuid.UUID:
    expected = os.environ.get("HYPERMESH_PROTECTION_REVIEW_TOKEN", "")
    guard_credential(expected, "HYPERMESH_PROTECTION_REVIEW_TOKEN")
    identity = os.environ.get("HYPERMESH_PROTECTION_REVIEWER_ID", "")
    try:
        principal = uuid.UUID(identity)
    except ValueError:
        raise HTTPException(503, "Protection review identity is not configured") from None
    if len(expected) < 32:
        raise HTTPException(503, "Protection review credential is not configured")
    if not token or not secrets.compare_digest(token.encode(), expected.encode()):
        raise HTTPException(401, "Protection review credential required")
    return principal


async def transaction(call):
    try:
        async with get_session_maker()() as session:
            async with session.begin():
                return await session.run_sync(call)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except (SQLAlchemyError, RuntimeError):
        raise HTTPException(503, "Protection registry unavailable") from None


@router.post("/approvals", status_code=201)
async def approve_evidence(body: ApprovalCommand, x_protection_review_token: str | None = Header(default=None)):
    principal = reviewer(x_protection_review_token)
    approval_id = await transaction(lambda session: approve(session, body.tenant_id, principal, body))
    return {"approval_id": str(approval_id), "placement_enabled": False}


@router.post("/lookup")
async def lookup(body: LookupCommand, x_protection_review_token: str | None = Header(default=None)):
    reviewer(x_protection_review_token)
    modes = await transaction(lambda session: approved_modes(session, body.tenant_id, body.device_id, body.binding))
    return {"approved_modes": sorted(str(m) for m in modes), "placement_enabled": False}


@router.post("/approvals/{approval_id}/revoke")
async def revoke_evidence(approval_id: uuid.UUID, body: RevokeCommand, x_protection_review_token: str | None = Header(default=None)):
    principal = reviewer(x_protection_review_token)
    changed = await transaction(lambda session: revoke(session, body.tenant_id, approval_id, principal, body.reason))
    return {"revoked": changed}
