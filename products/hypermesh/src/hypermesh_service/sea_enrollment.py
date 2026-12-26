"""Atomic first-key enrollment. Auth verifies the OIDC and SEA proofs."""
import os
import secrets
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from hypermesh_service.enrollment_history import Attested, enroll
from hypermesh_service.credential_guard import check_strength, guard_credential


def authorize(request: Request):
    role = "PLANE_SEA_ENROLLMENT_TOKEN"
    secret = os.getenv(role, "")
    check_strength(secret)
    guard_credential(secret, role)
    headers = request.headers.getlist("authorization")
    if len(headers) != 1 or not secrets.compare_digest(headers[0].encode(), f"Bearer {secret}".encode()):
        raise HTTPException(403, "Auth enrollment credential required")


router = APIRouter(prefix="/hypermesh/internal/auth/sea", dependencies=[Depends(authorize)])


class Account(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant: UUID
    account: str = Field(pattern=r"^[0-9a-f]{64}$")


class Proof(Account):
    history: Attested | None = None
    challenge: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
    principal: str = Field(pattern=r"^[A-Za-z0-9_-]{64}[.][A-Za-z0-9_-]{64}$")


def execute(request, body, query, **params):
    tenant = str(body.tenant)
    if not body.tenant.int or tenant != os.getenv("SEA_ENROLLMENT_TENANT_ID"):
        raise HTTPException(403, "Unknown enrollment tenant")
    engine = getattr(getattr(request.app.state, "hm_persist", None), "engine", None)
    if engine is None:
        raise HTTPException(503, "Enrollment unavailable")
    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"), {"tenant": tenant})
        row = db.execute(text(query), dict(tenant=body.tenant, account=body.account, **params)).one_or_none()
        if row is not None and isinstance(body, Proof) and body.history is not None:
            enroll(db, body)
        return row


@router.post("/challenge")
def challenge(request: Request, body: Account):
    nonce = secrets.token_urlsafe(32)
    row = execute(request, body, """
        INSERT INTO auth_sea_enrollment (tenant_id, account, challenge, expires_at)
        VALUES (:tenant, :account, :nonce, clock_timestamp() + interval '2 minutes')
        ON CONFLICT (tenant_id, account) DO UPDATE
        SET challenge=excluded.challenge, expires_at=excluded.expires_at
        RETURNING principal
    """, nonce=nonce)
    return {"challenge": nonce, "principal": row.principal}


@router.post("/complete")
def complete(request: Request, body: Proof):
    try:
        row = execute(request, body, """
            UPDATE auth_sea_enrollment SET principal=:key, challenge=NULL, expires_at=NULL
            WHERE tenant_id=:tenant AND account=:account AND challenge=:nonce
              AND expires_at > clock_timestamp() AND (principal IS NULL OR principal=:key)
            RETURNING principal
        """, key=body.principal, nonce=body.challenge)
    except IntegrityError:
        raise HTTPException(409, "Enrollment conflict") from None
    if row is None:
        raise HTTPException(409, "Challenge expired, consumed or key mismatch")
    return {"principal": row.principal}
