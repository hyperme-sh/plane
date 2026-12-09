"""Shared pause and drain state for gateway replicas."""

from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from hypermesh_service.lab_hosts import transaction
from hypermesh_service.models import HypermeshGatewayControl, HypermeshLease
from hypermesh_service.safety_flags import _require_gateway

router = APIRouter(prefix="/hypermesh/gateway", tags=["gateway-control"])


class Control(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paused: bool = False
    draining: bool = False


class ControlView(Control):
    updated_at: datetime


@router.get("/control", response_model=ControlView)
async def get_control(request: Request):
    record = _require_gateway(request)
    async with transaction(record.tenant_id) as session:
        row = await session.get(HypermeshGatewayControl, record.tenant_id)
        if row is None:
            now = datetime.now(UTC)
            return ControlView(paused=False, draining=False, updated_at=now)
        return ControlView(paused=row.paused, draining=row.draining, updated_at=row.updated_at)


@router.put("/control", response_model=ControlView)
async def put_control(request: Request, body: Control):
    record = _require_gateway(request)
    now = datetime.now(UTC)
    async with transaction(record.tenant_id) as session:
        stmt = insert(HypermeshGatewayControl).values(
            tenant_id=record.tenant_id,
            paused=body.paused,
            draining=body.draining,
            updated_at=now,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[HypermeshGatewayControl.tenant_id],
            set_={"paused": body.paused, "draining": body.draining, "updated_at": now},
        )
        await session.execute(stmt)
        row = await session.get(HypermeshGatewayControl, record.tenant_id)
        if row is None:
            raise HTTPException(503, "Gateway control state could not be saved")
        return ControlView(paused=row.paused, draining=row.draining, updated_at=row.updated_at)


RunState = Literal["running", "paused", "draining", "cancelled"]
RunAction = Literal["resume", "pause", "drain", "cancel"]
_RUN_STATES: dict[RunAction, RunState] = {
    "resume": "running", "pause": "paused", "drain": "draining", "cancel": "cancelled",
}


class LeaseControl(BaseModel):
    state: RunState


class LeaseControlCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: RunAction


@router.get("/leases/{lease_id}/control", response_model=LeaseControl)
async def get_lease_control(request: Request, lease_id: UUID):
    gateway = _require_gateway(request)
    async with transaction(gateway.tenant_id) as session:
        state = await session.scalar(select(HypermeshLease.gateway_run_state).where(
            HypermeshLease.tenant_id == gateway.tenant_id, HypermeshLease.id == lease_id,
        ))
        if state is None:
            raise HTTPException(404, "Lease not found")
        return LeaseControl(state=state)


@router.put("/leases/{lease_id}/control", response_model=LeaseControl)
async def put_lease_control(request: Request, lease_id: UUID, body: LeaseControlCommand):
    gateway = _require_gateway(request)
    lease_scope = (
        HypermeshLease.tenant_id == gateway.tenant_id,
        HypermeshLease.id == lease_id,
    )
    desired = _RUN_STATES[body.action]
    async with transaction(gateway.tenant_id) as session:
        change = update(HypermeshLease).where(*lease_scope)
        if desired in {"paused", "draining"}:
            change = change.where(HypermeshLease.gateway_run_state != "cancelled")
        state = await session.scalar(change.values(gateway_run_state=desired).returning(
            HypermeshLease.gateway_run_state,
        ))
        if state is not None:
            return LeaseControl(state=state)
        existing = await session.scalar(select(HypermeshLease.gateway_run_state).where(*lease_scope))
        if existing is None:
            raise HTTPException(404, "Lease not found")
        raise HTTPException(409, "Resume the lease before changing its run control")
