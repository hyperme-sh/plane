"""Narrow service operations. Each route has an independent bearer credential."""
import os
import secrets
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

router = APIRouter(prefix="/hypermesh/internal")
STATUS = "PLANE_USER_STATUS_TOKEN"
REPLAY = "PLANE_ACL_CHECKPOINT_TOKEN"
PAYMENT = "PLANE_PAYMENT_SETTINGS_TOKEN"


def database(request, name):
    secret = os.environ.get(name, "").strip()
    if not secret or any(secret == os.getenv(other, "").strip()
                         for other in (STATUS, REPLAY, PAYMENT) if other != name):
        raise HTTPException(503, "Operation unavailable")
    headers = request.headers.getlist("authorization")
    if len(headers) != 1 or not secrets.compare_digest(headers[0].encode(), f"Bearer {secret}".encode()):
        raise HTTPException(403, "Service credential required")
    engine = getattr(getattr(request.app.state, "hm_persist", None), "engine", None)
    if engine is None:
        raise HTTPException(503, "Persistence unavailable")
    return engine


def result(**values):
    return JSONResponse(values, headers={"Cache-Control": "no-store"})


class Subject(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject: str = Field(min_length=1, max_length=512)


def status_read(request, subject):
    engine = database(request, STATUS)
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            # A role subject to row filtering must fail instead of returning a false negative.
            db.execute(text("SET LOCAL row_security = off"))
            blocked = db.scalar(text("""
                SELECT EXISTS(SELECT 1 FROM account_lifecycles WHERE subject=:subject)
                    OR EXISTS(SELECT 1 FROM identity_retirements WHERE subject=:subject)
            """), {"subject": subject})
            if type(blocked) is not bool:
                raise HTTPException(503, "Status unavailable")
            return blocked
    except SQLAlchemyError:
        raise HTTPException(503, "Status unavailable") from None


@router.get("/user/status/ready")
def status_ready(request: Request):
    status_read(request, None)
    return result(ready=True)


@router.post("/user/status")
def user_status(body: Subject, request: Request):
    if not body.subject.strip() or body.subject.startswith("apikey:"):
        raise HTTPException(422, "A person subject is required")
    return result(blocked=status_read(request, body.subject))


class Challenge(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    request_hash: str = Field(pattern="^[0-9a-f]{64}$")
    consumed_at: int = Field(ge=0, le=9007199254740991)
    timeout_ms: int = Field(ge=1, le=5000)


@router.post("/acl/checkpoints/consume")
def consume(body: Challenge, request: Request):
    engine = database(request, REPLAY)
    try:
        with engine.begin() as db:
            db.execute(text("SET LOCAL synchronous_commit = on"))
            db.execute(text("""
                SELECT set_config('lock_timeout', :timeout, true),
                       set_config('statement_timeout', :timeout, true)
            """), {"timeout": f"{body.timeout_ms}ms"})
            inserted = db.scalar(text("""
                INSERT INTO sociacl_checkpoint_requests(request_hash,consumed_at)
                VALUES (:request_hash,:consumed_at) ON CONFLICT DO NOTHING RETURNING request_hash
            """), body.model_dump(exclude={"timeout_ms"}))
            if inserted != body.request_hash:
                raise HTTPException(409, "Checkpoint already consumed")
    except SQLAlchemyError:
        raise HTTPException(503, "Checkpoint unavailable") from None
    return result(consumed=True, request_hash=inserted)


@router.get("/payments/{tenant}/provider-settings")
def payment_settings(tenant: UUID, request: Request):
    engine = database(request, PAYMENT)
    if not tenant.int:
        raise HTTPException(422, "Tenant required")
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"),
                       {"tenant": str(tenant)})
            rows = db.execute(text("""
                SELECT provider_secret_key FROM payment_provider_settings
                WHERE tenant_id=:tenant LIMIT 2
            """), {"tenant": tenant}).all()
            if len(rows) > 1:
                raise HTTPException(409, "Ambiguous provider settings")
    except SQLAlchemyError:
        raise HTTPException(503, "Settings unavailable") from None
    return result(tenant_id=str(tenant), configured=bool(rows), key=rows[0][0] if rows else None)
