"""AI requests are scoped by tenant, actor and the original request UUID."""
from contextlib import contextmanager
import json
import os
from typing import Annotated, Literal
from uuid import UUID

from controlplane_accounting import AccountingError, Scope
from controlplane_accounting.config import configured_backend
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Security
from fastapi.encoders import jsonable_encoder
from fastapi.security import HTTPBearer
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text

from hypermesh_service.ai_accounting import InferenceAccounting
from hypermesh_service.ai_journal import PostgresJournal
from hypermesh_service.ai_decision import PostgresDecisionJournal
from hypermesh_service.ai_review import PostgresReviewJournal, ReviewError, lookup_model_rates
from hypermesh_service.data_credentials import AI, AI_PURCHASE, AI_TASK_ISSUER, authorize_data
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


class ReviewRead(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["read"]


class ReviewPrepare(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["prepare"]
    input_fingerprint: str = Field(min_length=64, max_length=64, pattern="^[a-f0-9]{64}$")
    review_class: Literal["aiuditor.review", "aiuditor.internal_evaluation"]
    subject: dict


class ReviewBegin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["begin_attempt"]
    attempt: Literal[1, 2]
    platform_only: bool
    model: str | None = Field(default=None, min_length=1, max_length=256)


class ModelRatesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    models: list[str] = Field(min_length=1, max_length=64)


class ReviewMeasured(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["measured"]
    attempt: Literal[1, 2]
    outcome: str = Field(min_length=1, max_length=128)
    model: str = Field(min_length=1, max_length=256)
    provider: str = Field(min_length=1, max_length=128)
    input_tokens: int = Field(strict=True, ge=0)
    output_tokens: int = Field(strict=True, ge=0)
    platform_only: bool
    cost_usd: str | None = None


class ReviewFinish(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["finish"]
    status: str = Field(min_length=1, max_length=64)
    reason: str | None = Field(default=None, max_length=256)
    attempts: int = Field(strict=True, ge=0, le=2)
    model_used: str | None = Field(default=None, max_length=256)
    usage: dict


DecisionClass = Literal[
    "decision.model_review",
    "decision.model_selection",
    "decision.pricing_advice",
    "decision.placement_advice",
]


class DecisionTaskRead(BaseModel):
    model_config = ConfigDict(extra="forbid")
    caller: Literal["conductor", "pricing"]


ModelName = Annotated[str, Field(min_length=1, max_length=256)]
ModelList = Annotated[list[ModelName], Field(max_length=128)]


class DecisionTaskContext(BaseModel):
    model_config = ConfigDict(extra="forbid")
    billing: Literal["platform", "token", "hourly", "customer_key"]
    user_id: UUID | None
    organization_id: UUID | None
    allowed_models: ModelList | None
    capable_models: ModelList | None
    performance_pin: ModelName | None


class DecisionTaskBinding(DecisionTaskContext, DecisionTaskRead):
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def customer_owner(self):
        if self.billing != "platform" and self.user_id is None:
            raise ValueError("Customer billing requires a task owner")
        return self


class DecisionScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    caller: str = Field(min_length=1, max_length=128)
    decision_class: DecisionClass


class DecisionRead(DecisionScope):
    action: Literal["read"]


class DecisionPrepare(DecisionScope):
    action: Literal["prepare"]
    input_fingerprint: str = Field(min_length=64, max_length=64, pattern="^[a-f0-9]{64}$")
    subject: dict


class DecisionBegin(DecisionScope):
    action: Literal["begin_attempt"]
    attempt: Literal[1, 2]
    platform_only: bool
    hourly_internal: bool = False
    customer_key: bool = False
    model: str | None = Field(default=None, min_length=1, max_length=256)


class DecisionMeasured(DecisionScope):
    action: Literal["measured"]
    attempt: Literal[1, 2]
    outcome: str = Field(min_length=1, max_length=128)
    model: str = Field(min_length=1, max_length=256)
    provider: str = Field(min_length=1, max_length=128)
    input_tokens: int = Field(strict=True, ge=0)
    output_tokens: int = Field(strict=True, ge=0)
    platform_only: bool
    hourly_internal: bool = False
    customer_key: bool = False


class DecisionFinish(DecisionScope):
    action: Literal["finish"]
    status: str = Field(min_length=1, max_length=64)
    reason: str | None = Field(default=None, max_length=256)
    attempts: int = Field(strict=True, ge=0, le=2)
    model_used: str | None = Field(default=None, max_length=256)
    usage: dict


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


@router.post("/model-rates", dependencies=service)
def model_rates(body: ModelRatesRequest):
    try:
        return result(models=lookup_model_rates(body.models))
    except ReviewError as exc:
        raise HTTPException(exc.status_code, exc.http_detail) from None


@router.post("/review-requests/{request_id}", dependencies=service)
async def review_request(
    request: Request,
    tenant: UUID,
    request_id: UUID,
    body: ReviewRead | ReviewPrepare | ReviewBegin | ReviewMeasured | ReviewFinish,
):
    dsn = getattr(request.app.state, "ai_database", None)
    if not dsn:
        raise HTTPException(503, "AI review persistence unavailable")
    journal = PostgresReviewJournal(dsn)
    try:
        if body.action == "read":
            return result(**await journal.read(tenant, request_id))
        if body.action == "prepare":
            row = await journal.prepare(
                tenant,
                request_id,
                input_fingerprint=body.input_fingerprint,
                review_class=body.review_class,
                subject=body.subject,
            )
            return result(**row)
        if body.action == "begin_attempt":
            return result(**await journal.begin_attempt(
                tenant,
                request_id,
                attempt=body.attempt,
                platform_only=body.platform_only,
                model=body.model,
            ))
        if body.action == "measured":
            return result(**await journal.measured(
                tenant, request_id, attempt=body.attempt, outcome=body.outcome, model=body.model,
                provider=body.provider, input_tokens=body.input_tokens,
                output_tokens=body.output_tokens, platform_only=body.platform_only))
        row = await journal.finish(
            tenant, request_id, status=body.status, reason=body.reason, attempts=body.attempts,
            model_used=body.model_used, usage=body.usage,
        )
        return result(**row)
    except ReviewError as exc:
        raise HTTPException(exc.status_code, exc.http_detail) from None


@router.put("/decision-tasks/{task_id}", dependencies=authority(AI_TASK_ISSUER))
def bind_decision_task(request: Request, tenant: UUID, task_id: UUID, body: DecisionTaskBinding):
    params = dict(tenant=tenant, task=task_id, **body.model_dump())
    with transaction(request, tenant) as db:
        inserted = db.execute(text("""
            INSERT INTO ai_decision_tasks
                (tenant_id, caller, task_id, billing, user_id, organization_id,
                 allowed_models, capable_models, performance_pin, expires_at)
            VALUES (:tenant, :caller, :task, :billing, :user_id, :organization_id,
                    :allowed_models, :capable_models, :performance_pin, :expires_at)
            ON CONFLICT (tenant_id, caller, task_id) DO NOTHING
            RETURNING task_id
        """), params).scalar_one_or_none()
        if inserted is None:
            existing = db.execute(text("""
                SELECT caller, billing, user_id, organization_id, allowed_models,
                       capable_models, performance_pin, expires_at
                FROM ai_decision_tasks
                WHERE tenant_id = :tenant AND caller = :caller AND task_id = :task
            """), params).mappings().one()
            if dict(existing) != body.model_dump():
                raise HTTPException(409, "Decision task already bound")
    return result(accepted=True)


@router.post("/decision-tasks/{task_id}", dependencies=service, response_model=DecisionTaskContext)
def decision_task(request: Request, tenant: UUID, task_id: UUID, body: DecisionTaskRead):
    with transaction(request, tenant) as db:
        row = db.execute(text("""
            SELECT billing, user_id, organization_id, allowed_models, capable_models, performance_pin
            FROM ai_decision_tasks
            WHERE tenant_id = :tenant AND caller = :caller AND task_id = :task
              AND expires_at > CURRENT_TIMESTAMP
        """), {"tenant": tenant, "caller": body.caller, "task": task_id}).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "Decision task unavailable")
    context = DecisionTaskContext.model_validate(dict(row))
    return result(**context.model_dump(mode="json"))


@router.post("/decision-requests/{request_id}", dependencies=service)
async def decision_request(
    request: Request,
    tenant: UUID,
    request_id: UUID,
    body: DecisionRead | DecisionPrepare | DecisionBegin | DecisionMeasured | DecisionFinish,
):
    dsn = getattr(request.app.state, "ai_database", None)
    if not dsn:
        raise HTTPException(503, "AI decision persistence unavailable")
    journal = PostgresDecisionJournal(dsn)
    scope = (body.caller, body.decision_class)
    try:
        if body.action == "read":
            return result(
                **await journal.read(tenant, scope[0], scope[1], request_id),
            )
        if body.action == "prepare":
            row = await journal.prepare(
                tenant,
                scope[0],
                scope[1],
                request_id,
                input_fingerprint=body.input_fingerprint,
                subject=body.subject,
            )
            return result(**row)
        if body.action == "begin_attempt":
            return result(**await journal.begin_attempt(
                tenant,
                scope[0],
                scope[1],
                request_id,
                attempt=body.attempt,
                platform_only=body.platform_only,
                hourly_internal=body.hourly_internal,
                customer_key=body.customer_key,
                model=body.model,
            ))
        if body.action == "measured":
            return result(**await journal.measured(
                tenant,
                scope[0],
                scope[1],
                request_id,
                attempt=body.attempt,
                outcome=body.outcome,
                model=body.model,
                provider=body.provider,
                input_tokens=body.input_tokens,
                output_tokens=body.output_tokens,
                platform_only=body.platform_only,
                hourly_internal=body.hourly_internal,
                customer_key=body.customer_key,
            ))
        row = await journal.finish(
            tenant,
            scope[0],
            scope[1],
            request_id,
            status=body.status,
            reason=body.reason,
            attempts=body.attempts,
            model_used=body.model_used,
            usage=body.usage,
        )
        return result(**row)
    except ReviewError as exc:
        raise HTTPException(exc.status_code, exc.http_detail) from None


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
