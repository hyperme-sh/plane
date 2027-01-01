"""Account-owner key operations. Only the closure coordinator may mutate."""
import asyncio
from datetime import UTC, datetime
from uuid import UUID

from controlplane_identity import account_lifecycle as lifecycle
from fastapi import APIRouter, HTTPException, Request
from jwt import InvalidTokenError
from pydantic import BaseModel, ConfigDict, AwareDatetime, Field
from sqlalchemy import text

from hypermesh_service import api_keys as keys

router = APIRouter(prefix="/api-keys/internal", include_in_schema=False)
LIMIT = 100_000


class Owner(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject: str = Field(min_length=1, max_length=512)
    closed_at: AwareDatetime


class Status(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key_id: UUID


def authorize(request, body=None):
    if (len(request.headers.getlist("X-Account-Lifecycle-Token")) != 1
            or not lifecycle.authorized_call(request.headers, mutation=body is not None)):
        raise HTTPException(403, "Account authority required")
    if body and (not body.subject.strip() or body.subject.startswith("apikey:")
                 or body.closed_at > datetime.now(UTC)):
        raise HTTPException(422, "Exact account subject and closure time required")


def lock(db, tid, subject):
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
               {"key": f"api-key-owner:{tid}:{subject}"})
    return db.scalar(text("""
        SELECT closed_at FROM api_key_owner_closures
        WHERE tenant_id=:tid AND subject=:subject
    """), dict(tid=tid, subject=subject))


def require_open(db, tid, subject):
    if lock(db, tid, subject) is not None:
        raise HTTPException(403, "Account unavailable")


@router.post("/account-status")
async def status(request: Request, body: Status):
    authorize(request)
    tid = keys.tenant(request)
    with keys.transaction(request, tid) as db:
        subject = db.scalar(text("""
            SELECT created_by_sub FROM api_keys k
            WHERE tenant_id=:tid AND id=:key AND revoked_at IS NULL
              AND NOT EXISTS (SELECT FROM api_key_owner_closures c
                              WHERE c.tenant_id=k.tenant_id AND c.subject=k.created_by_sub)
        """), dict(tid=tid, key=body.key_id))
    if not subject or subject.startswith("apikey:"):
        return {"blocked": True}
    try:
        await asyncio.to_thread(lifecycle.require_open_account, {"sub": subject, "tenant_id": str(tid)})
    except InvalidTokenError:
        return {"blocked": True}
    return {"blocked": False}


async def permit(body, tid):
    try:
        await lifecycle.require_closure_permit(**body.model_dump(), tenant_id=tid)
    except RuntimeError:
        raise HTTPException(503, "Account closure permit unavailable") from None


def inventory(db, tid, subject, remaining):
    rows = db.execute(text("""
        SELECT id,key_fingerprint AS fingerprint,purpose FROM api_keys
        WHERE tenant_id=:tid AND created_by_sub=:subject ORDER BY id LIMIT :bound
    """), dict(tid=tid, subject=subject, bound=remaining+1)).mappings().all()
    if len(rows) > remaining:
        raise HTTPException(503, "Key inventory exceeds limit")
    return [dict(row) for row in rows]


@router.post("/owner-inventory")
async def owner_inventory(request: Request, body: Owner):
    authorize(request, body)
    await permit(body, None)
    found = []
    with keys.transaction(request, UUID(int=0)) as db:
        for tid in db.scalars(text("SELECT id FROM tenants ORDER BY id")).all():
            db.execute(text("SELECT set_config('app.current_tenant_id',:tid,true)"), {"tid": str(tid)})
            found.extend(dict(row, tenant_id=tid) for row in inventory(db, tid, body.subject, LIMIT-len(found)))
    return {"keys": found}


@router.post("/close-owner")
async def close(request: Request, body: Owner):
    authorize(request, body)
    tid = keys.tenant(request)
    await permit(body, tid)
    params = dict(tid=tid, **body.model_dump())
    with keys.transaction(request, tid) as db:
        closed = lock(db, tid, body.subject)
        if closed is None:
            db.execute(text("""
                INSERT INTO api_key_owner_closures (tenant_id,subject,closed_at)
                VALUES (:tid,:subject,:closed_at)
            """), params)
        elif closed != body.closed_at:
            raise HTTPException(409, "Closure timestamp conflict")
        db.execute(text("""
            UPDATE api_keys SET revoked_at=:closed_at
            WHERE tenant_id=:tid AND created_by_sub=:subject AND revoked_at IS NULL
        """), params)
        return {"keys": inventory(db, tid, body.subject, LIMIT)}


@router.post("/purge-owner")
async def purge(request: Request, body: Owner):
    authorize(request, body)
    tid = keys.tenant(request)
    try:
        scope = await lifecycle.closure_scope(**body.model_dump(), tenant_id=tid)
    except RuntimeError:
        raise HTTPException(503, "Account erasure permit unavailable") from None
    if not scope["erasure_allowed"] or not scope["keys_complete"]:
        raise HTTPException(409, "Account key erasure unavailable")
    expected = {UUID(str(row["id"])) for row in scope["keys"]}
    params = dict(tid=tid, subject=body.subject)
    with keys.transaction(request, tid) as db:
        if lock(db, tid, body.subject) != body.closed_at:
            raise HTTPException(409, "Closure timestamp mismatch")
        rows = db.execute(text("""
            SELECT id,revoked_at FROM api_keys
            WHERE tenant_id=:tid AND created_by_sub=:subject FOR UPDATE
        """), params)
        if any(row.id not in expected or row.revoked_at is None for row in rows):
            raise HTTPException(409, "Closed inventory mismatch")
        deleted = db.execute(text("""
            DELETE FROM api_keys WHERE tenant_id=:tid AND created_by_sub=:subject
        """), params)
        return {"deleted": deleted.rowcount, "remaining": 0}
