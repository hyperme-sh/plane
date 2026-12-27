"""AI requests are scoped by tenant, actor and the original request UUID."""
from contextlib import contextmanager
import json
import os
from typing import Literal
from uuid import UUID

from controlplane_accounting import AccountingError, Scope
from controlplane_accounting.config import configured_backend
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Security
from fastapi.encoders import jsonable_encoder
from fastapi.security import HTTPBearer
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from hypermesh_service.ai_accounting import InferenceAccounting
from hypermesh_service.ai_journal import PostgresJournal
from hypermesh_service.data_credentials import AI, AI_PURCHASE, authorize_data
from hypermesh_service.private_data import result


def authority(operation):
    def check(request: Request, tenant: UUID):
        authorize_data(request, operation)
        if request.headers.getlist("x-tenant-id") != [str(tenant)]:
            raise HTTPException(403, "Tenant differs")
    return [Security(HTTPBearer(scheme_name=operation, auto_error=False)), Depends(check)]


router = APIRouter(prefix="/hypermesh/internal/ai/{tenant}")
service = authority(AI)


@contextmanager
def transaction(request, tenant):
    engine = getattr(getattr(request.app.state, "hm_persist", None), "engine", None)
    if engine is None:
        raise HTTPException(503, "AI persistence unavailable")
    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"),
                   {"tenant": str(tenant)})
        yield db


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid")
    organization_id: UUID | None = None


class Prepare(Command):
    action: Literal["prepare"]
    model: str = Field(min_length=1, max_length=256)
    prompt: str = Field(min_length=1, max_length=100000)
    max_tokens: int = Field(strict=True, ge=1, le=128000)


class Measure(Command):
    action: Literal["measured"]
    text: str
    input_tokens: int = Field(strict=True, ge=0)
    output_tokens: int = Field(strict=True, ge=0)
    outcome: Literal["complete", "connection_failed"] = "complete"


class Step(Command):
    action: Literal["read", "claim", "finish"]


def accounting(dsn):
    config = dict(os.environ)
    config["ACCOUNTING_DATABASE_URL"] = os.getenv("ACCOUNTING_DATABASE_URL") or dsn
    config["ACCOUNTING_BACKEND"] = config.get("AI_ACCOUNTING_BACKEND", "internal")
    resources = json.loads(config.get("AI_ACCOUNTING_MODEL_RESOURCES_JSON", "{}"))
    limits = json.loads(config.get("AI_ACCOUNTING_MODEL_INPUT_LIMITS_JSON", "{}"))
    if not isinstance(resources, dict) or not isinstance(limits, dict):
        raise ValueError("Invalid model configuration")
    for value in resources.values():
        if not isinstance(value, str) or value != "listing:" + str(UUID(value.removeprefix("listing:"))):
            raise ValueError("Invalid model funding resource")
    backend = configured_backend(config, authorize=lambda scope, op: op != "grant", units=("tokens",))
    return InferenceAccounting(backend, PostgresJournal(dsn), mode=config["ACCOUNTING_BACKEND"],
                               model_resources=resources, input_limits=limits)


@router.post("/accounting-requests/{actor}/{operation_id}", dependencies=service)
async def accounting_request(request: Request, tenant: UUID, actor: UUID, operation_id: UUID,
                             body: Prepare | Measure | Step):
    dsn = getattr(request.app.state, "ai_database", None)
    if not dsn:
        raise HTTPException(503, "AI accounting unavailable")
    scope = Scope(str(tenant), str(actor))
    owner = accounting(dsn)
    try:
        if body.action == "read":
            row = await owner.journal.read(scope, operation_id)
            return result(mode=row["mode"], organization_id=row.get("organization_id"))
        bound = (owner.for_organization(scope, body.organization_id, operation_id)
                 if body.organization_id else owner)
        arguments = body.model_dump(exclude={"organization_id", "action"})
        methods = {"prepare": bound.prepare, "claim": bound.claim,
                   "measured": bound.measured, "finish": bound.finish}
        row = await methods[body.action](scope, operation_id, **arguments)
        if body.action != "finish":
            return result(stage=row["stage"])
        return result(**row)
    except AccountingError as exc:
        raise HTTPException(exc.status_code, exc.code) from None
    finally:
        if hasattr(owner.backend, "aclose"):
            await owner.backend.aclose()


@router.get("/usage/history", dependencies=service)
def history(request: Request, tenant: UUID, user_id: UUID | None = None,
            limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)):
    params = dict(tenant=tenant, user=user_id, limit=limit, offset=offset)
    conditions = " FROM plane_ai_usage WHERE tenant_id=:tenant AND (CAST(:user AS uuid) IS NULL OR user_id=:user)"
    with transaction(request, tenant) as db:
        count = db.scalar(text("SELECT count(*)" + conditions), params)
        rows = db.execute(text("SELECT id, user_id, created_at, model, input_tokens, output_tokens"
                               + conditions + " ORDER BY created_at DESC, id LIMIT :limit OFFSET :offset"),
                          params).mappings()
        return result(items=[jsonable_encoder(dict(row)) for row in rows], total=count)


@router.get("/usage/summary", dependencies=service)
def summary(request: Request, tenant: UUID):
    with transaction(request, tenant) as db:
        inputs, outputs = db.execute(text("""
            SELECT coalesce(sum(input_tokens),0), coalesce(sum(output_tokens),0)
            FROM plane_ai_usage WHERE tenant_id=:tenant"""), dict(tenant=tenant)).one()
        return result(input_tokens=int(inputs), output_tokens=int(outputs))


@router.get("/audit/{operation_id}", dependencies=service)
def audit(request: Request, tenant: UUID, operation_id: UUID):
    with transaction(request, tenant) as db:
        row = db.execute(text("""SELECT status,unfunded_tokens FROM plane_ai_budget_audit
            WHERE tenant_id=:tenant AND operation_id=:id"""), dict(tenant=tenant, id=operation_id)).first()
        if not row:
            raise HTTPException(404, "Unknown operation")
        return result(status=row.status, unfunded_tokens=row.unfunded_tokens)


class License(BaseModel):
    model_config = ConfigDict(extra="forbid")
    license_hash: str = Field(pattern="^[a-f0-9]{64}$")


class Purchase(License):
    listing_id: UUID


@router.put("/entitlements/{buyer}/{purchase}", dependencies=authority(AI_PURCHASE))
def grant(request: Request, tenant: UUID, buyer: UUID, purchase: UUID, body: Purchase):
    params = dict(tenant=tenant, buyer=buyer, purchase=purchase, listing=body.listing_id,
                  digest=body.license_hash)
    with transaction(request, tenant) as db:
        existing = db.scalar(text("""
            INSERT INTO plane_ai_entitlements AS e
            SELECT :tenant,:purchase,:buyer,:listing,:digest
            FROM plane_marketplace_listings WHERE tenant_id=:tenant AND id=:listing
                AND listing->>'listing_type'='agent'
            ON CONFLICT (tenant_id,purchase_id) DO UPDATE SET buyer_id=e.buyer_id
            WHERE e.buyer_id=:buyer AND e.listing_id=:listing AND e.license_hash=:digest
            RETURNING purchase_id"""), params)
        if not existing:
            raise HTTPException(409, "Purchase or listing differs")
        return result(accepted=True)


@router.post("/entitlements/{buyer}/{purchase}", dependencies=service)
def entitled(request: Request, tenant: UUID, buyer: UUID, purchase: UUID, body: License):
    with transaction(request, tenant) as db:
        allowed = db.scalar(text("""SELECT EXISTS(SELECT FROM plane_ai_entitlements
            WHERE tenant_id=:tenant AND purchase_id=:purchase AND buyer_id=:buyer AND license_hash=:digest)"""),
            dict(tenant=tenant, purchase=purchase, buyer=buyer, digest=body.license_hash))
        return result(allowed=allowed)


@router.get("/outbox", dependencies=service)
def pending(request: Request, tenant: UUID, inference: UUID | None = None):
    with transaction(request, tenant) as db:
        rows = db.execute(text("""SELECT event_id,envelope FROM plane_ai_usage
            WHERE tenant_id=:tenant AND delivered_at IS NULL
              AND (CAST(:id AS uuid) IS NULL OR id=:id) ORDER BY created_at LIMIT 50"""),
            dict(tenant=tenant, id=inference))
        return result(items=[dict(event_id=str(row.event_id), envelope=row.envelope) for row in rows])


@router.post("/outbox/{event_id}/ack", dependencies=service)
def acknowledge(request: Request, tenant: UUID, event_id: UUID):
    with transaction(request, tenant) as db:
        if not db.scalar(text("""UPDATE plane_ai_usage SET delivered_at=coalesce(delivered_at,now())
            WHERE tenant_id=:tenant AND event_id=:event RETURNING id"""), dict(tenant=tenant, event=event_id)):
            raise HTTPException(404, "Unknown event")
        return result(accepted=True)
