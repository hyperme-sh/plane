"""Derived status for Verification on an already tenant-scoped Plane transaction."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Connection, text


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    tenant_id: UUID
    member_id: UUID
    subject_digest: str = Field(pattern=r"^[a-f0-9]{64}$", max_length=64, repr=False)


class Status(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    revision: int = Field(gt=0, lt=2**63)
    identity_verified: bool
    research_until: int | None = Field(gt=0, lt=2**63)
    retired: bool

    @model_validator(mode="after")
    def check_retirement(self):
        if self.retired and (self.identity_verified or self.research_until is not None):
            raise ValueError("Retired status cannot retain identity or grants")
        return self


def publish(db: Connection, binding: Binding, status: Status) -> bool:
    """Only newer owner snapshots for the same binding may replace active state."""
    result = db.scalar(text("""
        INSERT INTO verification_status
            (tenant_id, member_id, subject_digest, revision, identity_verified, research_until, retired)
        VALUES (:tenant_id, :member_id, :subject_digest, :revision, :identity_verified, :research_until, :retired)
        ON CONFLICT (tenant_id, member_id) DO UPDATE SET
            revision=excluded.revision, identity_verified=excluded.identity_verified,
            research_until=excluded.research_until, retired=excluded.retired
        WHERE verification_status.subject_digest=excluded.subject_digest
          AND verification_status.revision < excluded.revision
          AND NOT verification_status.retired
        RETURNING revision
    """), {**binding.model_dump(), **status.model_dump()})
    return result is not None


def current(db: Connection, binding: Binding) -> Status | None:
    """Evaluate the grant on every read, including reads for reused model findings."""
    row = db.execute(text("""
        SELECT revision, identity_verified, retired,
               CASE WHEN identity_verified AND research_until > extract(epoch FROM statement_timestamp())
                    THEN research_until END AS research_until
        FROM verification_status
        WHERE tenant_id=:tenant_id AND member_id=:member_id AND subject_digest=:subject_digest
    """), binding.model_dump()).mappings().one_or_none()
    return Status(**row) if row is not None else None
