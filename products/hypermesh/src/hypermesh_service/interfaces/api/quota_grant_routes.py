"""Authorized organization reads and operator grants for the internal ledger."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from controlplane_accounting import AccountingError, Quantity, organization_scope
from controlplane_accounting.contract import Balance, MAX_AMOUNT
from hypermesh_service.lease_auth import current_billing_principal
from hypermesh_service.operator_auth import require_quota_grant_actor
from hypermesh_service.quota_grants import Grant
from hypermesh_service.tenant import require_tenant_id

router = APIRouter(prefix="/hypermesh/accounting", tags=["accounting"])


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["user", "organization"]
    id: UUID


class GrantQuantity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount: StrictInt = Field(ge=0, le=MAX_AMOUNT)
    unit: Literal["milliseconds", "tokens"]


class GrantBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Target
    quantity: GrantQuantity
    reason: str

    @field_validator("reason")
    @classmethod
    def reason_is_present(cls, value):
        if not value.strip() or "\x00" in value:
            raise ValueError("A grant reason is required")
        return value


async def _organization_ledger(request: Request, organization_id: UUID):
    tenant_id = require_tenant_id(request)
    principal, _ = await current_billing_principal(request, tenant_id)
    if principal.kind != "tenant_session" or getattr(request.state, "billing_organization_id", None) != organization_id:
        raise HTTPException(403, "Current organization quota authority required")
    accounting = request.app.state.hm_store.accounting
    if accounting is None or accounting.mode != "internal":
        raise HTTPException(409, "Organization quota requires the internal accounting backend")
    return accounting, organization_scope(str(tenant_id), str(organization_id))


@router.get("/organizations/{organization_id}/capabilities")
async def organization_quota_capabilities(request: Request, organization_id: UUID):
    accounting, scope = await _organization_ledger(request, organization_id)
    try:
        return await accounting._call(accounting.backend.capabilities, scope)
    except AccountingError as exc:
        raise HTTPException(exc.status_code, "Accounting " + exc.code) from None


@router.get("/organizations/{organization_id}/balance")
async def organization_quota_balance(request: Request, organization_id: UUID, unit: Literal["milliseconds", "tokens"]):
    accounting, scope = await _organization_ledger(request, organization_id)
    try:
        return await accounting._call(accounting.backend.balance, scope, unit)
    except AccountingError as exc:
        raise HTTPException(exc.status_code, "Accounting " + exc.code) from None


@router.post("/grants")
async def grant_internal_quota(
    request: Request,
    body: GrantBody,
    actor: Annotated[tuple[UUID, str], Depends(require_quota_grant_actor)],
    idempotency_key: Annotated[str, Header()],
) -> Balance:
    if not idempotency_key.strip() or len(request.headers.getlist("Idempotency-Key")) != 1:
        raise HTTPException(422, "A single nonblank Idempotency-Key is required")
    accounting = request.app.state.hm_store.accounting
    if accounting is None or accounting.mode != "internal":
        raise HTTPException(409, "Quota grants require the internal accounting backend")
    grants = request.app.state.quota_grants
    if grants is None:
        raise HTTPException(503, "The internal grant ledger is unavailable")
    tenant, subject = actor
    quantity = Quantity(body.quantity.amount, body.quantity.unit)
    grant = Grant(tenant, subject, body.scope.kind, body.scope.id, quantity, body.reason, idempotency_key)
    try:
        return await accounting._call(grants.grant, grant)
    except AccountingError as exc:
        if exc.code == "invalid_request":
            raise HTTPException(422, "Invalid accounting grant quantity") from None
        if exc.code == "conflict":
            raise HTTPException(409, "Idempotency-Key is bound to a different grant") from None
        raise HTTPException(exc.status_code, "Accounting " + exc.code) from None
