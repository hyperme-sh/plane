"""Purpose-bound account owner effects; running leases and host peers survive."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from controlplane_identity.account_lifecycle import authorized_call, closure_scope
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert

from hypermesh_service.models import (
    HostOrganizationBinding,
    HypermeshDevice,
    HypermeshGateway,
    HypermeshHostRegistration,
    HypermeshLease,
    HypermeshModelOwnerClosure,
    HypermeshModelRevision,
    HypermeshRevokedTicket,
    HypermeshTicket,
)
from hypermesh_service.private_models.database import transaction

router = APIRouter(
    prefix="/hypermesh/internal/account-lifecycle", tags=["Internal account lifecycle"]
)
LIMIT = 100_000


class Owner(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject: str = Field(min_length=1, max_length=512)
    closed_at: AwareDatetime


async def authority(request, response, body):
    response.headers["Cache-Control"] = "no-store"
    if not authorized_call(request.headers, mutation=True):
        raise HTTPException(403, "Account lifecycle authority required")
    tid = getattr(request.state, "tenant_id", None)
    if tid is None:
        raise HTTPException(400, "X-Tenant-ID required")
    if (
        not body.subject.strip()
        or body.subject.startswith("apikey:")
        or body.closed_at > datetime.now(UTC)
    ):
        raise HTTPException(422, "Exact verified account scope required")
    try:
        scope = await closure_scope(
            subject=body.subject, closed_at=body.closed_at, tenant_id=tid
        )
    except RuntimeError:
        raise HTTPException(503, "Account closure scope unavailable") from None
    if scope["renter_alias_ambiguous"]:
        raise HTTPException(409, "Legacy renter attribution requires owner proof")
    return tid, scope


async def bounded(session, query):
    rows = list(await session.scalars(query.limit(LIMIT + 1)))
    if len(rows) > LIMIT:
        raise HTTPException(503, "Account owner inventory exceeds limit")
    return rows


async def inventory(session, tid, subject, scope, *, lock=False):
    renters = [uuid.UUID(value) for value in scope["renter_ids"]]
    leases = (
        select(HypermeshLease.id)
        .where(
            HypermeshLease.tenant_id == tid, HypermeshLease.renter_user_id.in_(renters)
        )
        .order_by(HypermeshLease.id)
    )
    bindings = select(HostOrganizationBinding.organization_id).where(
        HostOrganizationBinding.tenant_id == tid,
        HostOrganizationBinding.keycloak_sub == subject,
    )
    organizations = await bounded(
        session, bindings.with_for_update() if lock else bindings
    )
    devices = (
        select(HypermeshDevice.id)
        .where(
            HypermeshDevice.tenant_id == tid,
            HypermeshDevice.host_org_id.in_(organizations),
        )
        .order_by(HypermeshDevice.id)
    )
    models = (
        select(HypermeshModelRevision.id)
        .where(
            HypermeshModelRevision.tenant_id == tid,
            HypermeshModelRevision.owner_sub == subject,
        )
        .order_by(HypermeshModelRevision.id)
    )
    registrations = (
        select(HypermeshHostRegistration.id)
        .where(
            HypermeshHostRegistration.tenant_id == tid,
            HypermeshHostRegistration.owner_sub == subject,
        )
        .order_by(HypermeshHostRegistration.id)
    )
    result = {}
    for name, query in (
        ("model_ids", models),
        ("device_ids", devices),
        ("lease_ids", leases),
        ("registration_ids", registrations),
    ):
        result[name] = [
            str(value)
            for value in await bounded(
                session, query.with_for_update() if lock else query
            )
        ]
    result["organization_ids"] = [str(value) for value in organizations]
    result["has_resources"] = any(result.values())
    return result


@router.post("/owner-inventory")
async def owner_inventory(request: Request, response: Response, body: Owner):
    tid, scope = await authority(request, response, body)
    async with transaction(tid) as session:
        return await inventory(session, tid, body.subject, scope)


@router.post("/close-owner")
async def close_owner(request: Request, response: Response, body: Owner):
    tid, scope = await authority(request, response, body)
    if not scope["keys_complete"]:
        raise HTTPException(409, "Key revocation receipt must be recorded first")
    async with transaction(tid) as session:
        # Same no-row insertion fence as model upload creation and the existing
        # model-owner closure API; no blob or network call holds these locks.
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
            {"key": f"private-model-upload:{tid}"},
        )
        owned = await inventory(session, tid, body.subject, scope, lock=True)
        renters = [uuid.UUID(value) for value in scope["renter_ids"]]
        lease_ids = select(HypermeshLease.id).where(
            HypermeshLease.tenant_id == tid, HypermeshLease.renter_user_id.in_(renters)
        )
        leases = {uuid.UUID(value) for value in owned["lease_ids"]}
        if leases:
            await session.execute(
                update(HypermeshTicket)
                .where(
                    HypermeshTicket.tenant_id == tid,
                    HypermeshTicket.lease_id.in_(lease_ids),
                )
                .values(status="revoked")
            )
            await session.execute(
                insert(HypermeshRevokedTicket)
                .from_select(
                    ["lease_id", "tenant_id"],
                    select(HypermeshLease.id, HypermeshLease.tenant_id).where(
                        HypermeshLease.tenant_id == tid,
                        HypermeshLease.renter_user_id.in_(renters),
                    ),
                )
                .on_conflict_do_nothing(index_elements=["lease_id"])
            )
            confirmed = set(
                await session.scalars(
                    select(HypermeshRevokedTicket.lease_id).where(
                        HypermeshRevokedTicket.tenant_id == tid,
                        HypermeshRevokedTicket.lease_id.in_(lease_ids),
                    )
                )
            )
            if confirmed != leases:
                raise HTTPException(
                    409, "Ticket revocation scope conflicts with existing receipt"
                )
        organizations = [uuid.UUID(value) for value in owned["organization_ids"]]
        if organizations:
            await session.execute(
                update(HypermeshDevice)
                .where(
                    HypermeshDevice.tenant_id == tid,
                    HypermeshDevice.host_org_id.in_(organizations),
                    HypermeshDevice.enrolled.is_(True),
                )
                .values(owner_close_requested_at=func.coalesce(
                    HypermeshDevice.owner_close_requested_at, body.closed_at,
                ))
            )
        await session.execute(
            update(HypermeshHostRegistration)
            .where(
                HypermeshHostRegistration.tenant_id == tid,
                HypermeshHostRegistration.owner_sub == body.subject,
                HypermeshHostRegistration.state.in_(["pending", "approved"]),
            )
            .values(state="denied")
        )
        model_closed_at = None
        if owned["model_ids"]:
            marker = await session.get(
                HypermeshModelOwnerClosure, (tid, body.subject), with_for_update=True
            )
            if marker is not None and marker.closed_at > body.closed_at:
                raise HTTPException(
                    409, "Original model-owner closure cannot be replaced"
                )
            model_closed_at = marker.closed_at if marker is not None else body.closed_at
            if marker is None:
                session.add(
                    HypermeshModelOwnerClosure(
                        tenant_id=tid,
                        owner_sub=body.subject,
                        closed_at=body.closed_at,
                        recorded_at=datetime.now(UTC),
                        reason="Verified account closure",
                    )
                )
        # Only access/selling authority changes. No lease status/runtime fields,
        # device secrets, standing tunnels, job rows or financial records change.
        return {
            **owned,
            "tickets_revoked": True,
            "new_selling_disabled": True,
            "model_closure_recorded": bool(owned["model_ids"]),
            "model_closed_at": model_closed_at.isoformat() if model_closed_at else None,
        }


@router.get("/gateway-roster")
async def gateway_roster(request: Request, response: Response):
    """All registered receivers, independent of tickets, activity or ownership."""
    response.headers["Cache-Control"] = "no-store"
    if not authorized_call(request.headers, mutation=True):
        raise HTTPException(403, "Account lifecycle authority required")
    tid = getattr(request.state, "tenant_id", None)
    if tid is None:
        raise HTTPException(400, "X-Tenant-ID required")
    async with transaction(tid) as session:
        identifiers = await bounded(
            session,
            select(HypermeshGateway.id)
            .where(HypermeshGateway.tenant_id == tid)
            .order_by(HypermeshGateway.id),
        )
    return {
        "complete": True,
        "tenant_id": str(tid),
        "gateway_ids": [str(value) for value in identifiers],
    }
