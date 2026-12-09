"""Hypermesh-owned binding persistence for the verified enrollment workflow.

Trusted callers supply verified immutable subjects and hold lock_identity for
organization/membership/binding changes in one transaction. No authentication
or role grant is performed here. Sessions, GUCs and transaction completion belong
to callers. This package imports no service application or platform ORM model.
"""
import hashlib
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def lock_identity(session: AsyncSession, tenant_id: UUID, subject: str) -> None:
    """Preserve the existing transaction-scoped enrollment lock key exactly."""
    digest = hashlib.sha256(
        b"host-org-binding-v1\0" + tenant_id.bytes + subject.encode("utf-8")
    ).digest()
    lock_key = int.from_bytes(digest[:8], "big", signed=True)
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})


async def organization_id(session: AsyncSession, tenant_id: UUID, subject: str) -> UUID | None:
    """Read only the requested tenant and verified subject's organization UUID."""
    found = await session.execute(text(
        "SELECT organization_id FROM host_organization_bindings "
        "WHERE tenant_id = :tenant_id AND keycloak_sub = :subject"),
        {"tenant_id": tenant_id, "subject": subject})
    return found.scalar_one_or_none()


async def bind_organization(session: AsyncSession, tenant_id: UUID, subject: str,
                            organization_id: UUID) -> None:
    """Insert under the caller-held identity lock; schema enforces tenant/uniqueness."""
    await session.execute(text(
        "INSERT INTO host_organization_bindings "
        "(tenant_id, keycloak_sub, organization_id) "
        "VALUES (:tenant_id, :subject, :organization_id)"),
        {"tenant_id": tenant_id, "subject": subject, "organization_id": organization_id})
