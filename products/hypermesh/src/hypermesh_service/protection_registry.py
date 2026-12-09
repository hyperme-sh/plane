"""Transactional registry for independently reviewed evidence.

Only a trusted program-review integration may call approve/revoke with a verified
reviewer identity. There is deliberately no agent/renter write route. This does
not implement authentication, attestation, or positive protected placement.
"""

from datetime import UTC, datetime, timedelta
import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from hypermesh_service.domain.models import ProtectionMode
from hypermesh_service.models import HypermeshProtectionApproval, HypermeshDevice


class ProtectionBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    boot_id: str = Field(min_length=1, max_length=128)
    hardware: str = Field(min_length=1, max_length=512)
    firmware: str = Field(min_length=1, max_length=512)
    model_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    runtime_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    backend: str = Field(pattern=r"^(cpu|uma|discrete_gpu)$")
    context_tokens: int = Field(gt=0)

    @field_validator("boot_id", "hardware", "firmware")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if value != value.strip() or not value.strip():
            raise ValueError("identity must be nonblank and canonical")
        return value


class ApprovalInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    device_id: uuid.UUID
    mode: ProtectionMode
    binding: ProtectionBinding
    evidence_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    observed_at: datetime
    expires_at: datetime


def _scope(session: Session, tenant_id: uuid.UUID) -> None:
    # Transaction-local RLS context. Caller owns commit/rollback.
    session.execute(text("SELECT set_config('app.current_tenant_id', :tid, true)"), {"tid": str(tenant_id)})


def approve(session: Session, tenant_id: uuid.UUID, reviewer_id: uuid.UUID, evidence: ApprovalInput, *, now: datetime | None = None) -> uuid.UUID:
    now = now or datetime.now(UTC)
    if any(t.tzinfo is None or t.utcoffset() is None for t in (now, evidence.observed_at, evidence.expires_at)):
        raise ValueError("timezone-aware evidence required")
    if not evidence.observed_at <= now < evidence.expires_at <= evidence.observed_at + timedelta(hours=24):
        raise ValueError("expired, future or extended evidence window")
    _scope(session, tenant_id)
    device = session.scalar(select(HypermeshDevice.id).where(HypermeshDevice.tenant_id == tenant_id, HypermeshDevice.id == evidence.device_id, HypermeshDevice.archived_at.is_(None)))
    if device is None:
        raise ValueError("active device does not belong to review tenant")
    approval_id = uuid.uuid4()
    session.add(HypermeshProtectionApproval(
        id=approval_id, tenant_id=tenant_id, device_id=evidence.device_id,
        mode=str(evidence.mode), binding=evidence.binding.model_dump(),
        evidence_sha256=evidence.evidence_sha256, reviewed_by=reviewer_id,
        observed_at=evidence.observed_at, reviewed_at=now, expires_at=evidence.expires_at,
    ))
    session.flush()
    return approval_id


def revoke(session: Session, tenant_id: uuid.UUID, approval_id: uuid.UUID, reviewer_id: uuid.UUID, reason: str, *, now: datetime | None = None) -> bool:
    reason = reason.strip()
    if not reason or len(reason) > 256:
        raise ValueError("bounded revocation reason required")
    _scope(session, tenant_id)
    result = session.execute(update(HypermeshProtectionApproval).where(
        HypermeshProtectionApproval.tenant_id == tenant_id,
        HypermeshProtectionApproval.id == approval_id,
        HypermeshProtectionApproval.revoked_at.is_(None),
    ).values(revoked_at=now or datetime.now(UTC), revoked_by=reviewer_id, revocation_reason=reason))
    return result.rowcount == 1


def approved_modes(session: Session, tenant_id: uuid.UUID, device_id: uuid.UUID, binding: ProtectionBinding, *, now: datetime | None = None) -> set[ProtectionMode]:
    """Fresh exact-binding records only; not a live authorization decision."""
    now = now or datetime.now(UTC)
    _scope(session, tenant_id)
    rows = session.scalars(select(HypermeshProtectionApproval).join(
        HypermeshDevice, HypermeshDevice.id == HypermeshProtectionApproval.device_id,
    ).where(
        HypermeshDevice.tenant_id == tenant_id,
        HypermeshDevice.archived_at.is_(None),
        HypermeshProtectionApproval.tenant_id == tenant_id,
        HypermeshProtectionApproval.device_id == device_id,
        HypermeshProtectionApproval.binding == binding.model_dump(),
        HypermeshProtectionApproval.observed_at <= now,
        HypermeshProtectionApproval.reviewed_at <= now,
        HypermeshProtectionApproval.expires_at > now,
        HypermeshProtectionApproval.revoked_at.is_(None),
    ))
    return {ProtectionMode(row.mode) for row in rows}
