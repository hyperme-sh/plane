"""Project-wide admission for a sponsor's existing model lease."""

from datetime import timedelta
from typing import Annotated
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text

from hypermesh_service import bot_assignment as bots
from hypermesh_service.models import HypermeshRevokedTicket, HypermeshTicket

PROJECT_CONCURRENCY = 2
Project = Annotated[str, Field(min_length=1, max_length=256, pattern=r'^[!-~]+$')]
ModelRoute = Annotated[str, Field(min_length=1, max_length=64, pattern=r'^[!-~]+$')]


class SquadModelGrant(BaseModel):
    model_config = ConfigDict(extra='forbid')
    project_id: Project
    model_lease_id: UUID
    model_route: ModelRoute
    max_runs: Annotated[int, Field(strict=True, ge=1, le=bots.MAX_TASKS)]


async def lease_deadline(session, lease, now):
    """A renewed ticket may extend the original reservation window."""
    if lease.activated_at is None or lease.activated_at.timestamp() > now:
        raise HTTPException(403, 'Active sponsor model lease required')

    ticket_expiry = await session.scalar(select(HypermeshTicket.exp).where(
        HypermeshTicket.tenant_id == lease.tenant_id, HypermeshTicket.lease_id == lease.id,
    ))
    revoked = await session.scalar(select(HypermeshRevokedTicket.lease_id).where(
        HypermeshRevokedTicket.tenant_id == lease.tenant_id,
        HypermeshRevokedTicket.lease_id == lease.id,
    ))
    expiry = ticket_expiry or lease.activated_at + timedelta(hours=lease.reserved_hours)
    if lease.contract_until is not None:
        expiry = min(expiry, lease.contract_until)
    if revoked is not None or expiry.timestamp() <= now:
        raise HTTPException(403, 'Active sponsor model lease required')
    return expiry.timestamp()


async def require_project_slot(session, tenant_id, project_id, operation_id, now):
    # Bot rows independently serialize their assignment state. This lock
    # serializes admission across every bot in the same project.
    scope = dict(tenant=tenant_id, project=project_id, operation=operation_id, now=now)
    await session.execute(
        text('SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))'),
        {'key': f'squad-model:{tenant_id}:{project_id}'},
    )
    duplicate, occupied = (await session.execute(text("""
        SELECT coalesce(bool_or(run.key = :operation), false),
               count(*) FILTER (WHERE run.value->>'state' IN ('active', 'unknown')
                   AND CAST(run.value->>'squad_reserved_until' AS double precision) > :now)
        FROM visor_bots AS bot
        CROSS JOIN LATERAL jsonb_each(bot.state->'machine_operations') AS run
        WHERE bot.tenant_id = :tenant AND run.value->'caller'->>'project_id' = :project
    """), scope)).one()
    if duplicate or occupied >= PROJECT_CONCURRENCY:
        raise bots.Refused('Project operation already consumed or concurrency reached')
