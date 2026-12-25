"""One committed charge per wire grant. A lost response never refunds a charge."""
import os
import secrets
from typing import Literal
from uuid import UUID

from hypermesh_service.credential_guard import guard_credential
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

router = APIRouter(prefix="/hypermesh/internal/storage/wire")


class Charge(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant: UUID
    generation: UUID
    consumer: UUID
    reservation: UUID
    purpose: Literal["turn", "mediamtx"]
    reserved_bytes: int = Field(strict=True, ge=1, le=32_000_000_000)


class Grant(Charge):
    expires_at: int = Field(strict=True, gt=0)


def reserve(db, params, now):
    expires = min(now + 60, (now // 86400 + 1) * 86400)
    if expires - now < 3:
        raise HTTPException(409, "Wire accounting boundary")
    params = dict(params, issued=now, expires_at=expires)
    db.execute(text("""
        INSERT INTO wire_reservations
        (tenant_id,reservation_id,generation,consumer,purpose,issued_at,expires_at,reserved_bytes)
        VALUES (:tenant,:reservation,:generation,:consumer,:purpose,:issued,:expires_at,:reserved_bytes)
    """), params)
    claimed = db.scalar(text("""
        UPDATE wire_reservations SET claimed=true
        WHERE tenant_id=:tenant AND reservation_id=:reservation AND NOT claimed
        RETURNING reservation_id
    """), params)
    if claimed != params["reservation"]:
        raise HTTPException(409, "Wire claim unavailable")
    return expires


def verify(db, params, now):
    available = db.scalar(text("""
        SELECT EXISTS (
            SELECT FROM wire_reservations r JOIN wire_policies p USING (tenant_id)
            WHERE r.tenant_id=:tenant AND r.reservation_id=:reservation
              AND r.consumer=:consumer AND r.generation=:generation AND r.purpose=:purpose
              AND r.claimed AND p.enabled AND p.generation=r.generation
              AND r.reserved_bytes=:reserved_bytes AND r.expires_at=:expires_at
              AND p.daily_bytes BETWEEN 1 AND 32000000000
        )
    """), params)
    if available is not True or params["expires_at"] - now <= 2:
        raise HTTPException(409, "Wire grant unavailable")
    return params["expires_at"]


def transact(request, body, operation):
    token = os.getenv("PLANE_STORAGE_WIRE_TOKEN", "").strip()
    guard_credential(token, "PLANE_STORAGE_WIRE_TOKEN")
    headers = request.headers.getlist("authorization")
    if not token or len(headers) != 1 or not secrets.compare_digest(
        headers[0].encode(), f"Bearer {token}".encode()
    ):
        raise HTTPException(403, "Wire credential required")
    if not all(value.int for value in (body.tenant, body.generation, body.consumer, body.reservation)):
        raise HTTPException(422, "Wire identifiers required")
    engine = getattr(getattr(request.app.state, "hm_persist", None), "engine", None)
    if engine is None:
        raise HTTPException(503, "Wire accounting unavailable")
    try:
        with engine.begin() as db:
            db.execute(text("SET LOCAL statement_timeout='200ms'"))
            db.execute(text("SET LOCAL lock_timeout='100ms'"))
            db.execute(text("SELECT set_config('app.current_tenant_id',:id,true)"),
                       {"id": str(body.tenant)})
            if db.scalar(text("SELECT id FROM tenants WHERE id=:id FOR UPDATE"),
                         {"id": body.tenant}) != body.tenant:
                raise HTTPException(409, "Wire tenant unavailable")
            now = db.scalar(text("SELECT floor(extract(epoch FROM clock_timestamp()))::bigint"))
            expires = operation(db, body.model_dump(), now)
    except SQLAlchemyError:
        raise HTTPException(503, "Wire accounting unavailable") from None
    result = body.model_dump(mode="json")
    result.update(expires_at=expires, now=now)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/reserve")
def claim(body: Charge, request: Request):
    return transact(request, body, reserve)


@router.post("/verify")
def check(body: Grant, request: Request):
    return transact(request, body, verify)
