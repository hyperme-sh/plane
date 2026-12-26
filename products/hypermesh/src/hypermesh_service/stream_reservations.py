"""Private Storage relay ledger. Media and room authority stay with Storage."""
from contextlib import contextmanager
from ipaddress import ip_address
import os
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import STREAMS
from hypermesh_service.private_data import database, result

router = APIRouter(prefix="/hypermesh/internal/storage/streams")
CONFLICT = "Stream reservation unavailable"


class Tenant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID

    @field_validator("*")
    @classmethod
    def nonzero(cls, value):
        if isinstance(value, UUID) and not value.int:
            raise ValueError("Nonzero identifier required")
        return value


class Cleanup(Tenant):
    pass


class Acquire(Tenant):
    generation: UUID


class Policy(Acquire):
    controller_id: UUID


class Reserve(Policy):
    reservation_id: UUID
    room: str = Field(pattern=r"^[!-~]{1,512}$")
    principal: str = Field(pattern=r"^[!-~]{1,256}$")
    action: Literal["publish", "read"]
    source_ip: str
    token_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    expires_at: int = Field(strict=True, gt=0, le=2**53 - 1)

    @field_validator("source_ip")
    @classmethod
    def canonical(cls, value):
        if "%" in value or str(ip_address(value)) != value:
            raise ValueError("Canonical IP required")
        return value


class Lookup(Policy):
    path: str = Field(pattern=r"^stream/[a-f0-9]{32}/[a-f0-9]{32}$")
    token_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


class Consume(Lookup):
    reservation_id: UUID
    media_session: UUID


class Close(Tenant):
    controller_id: UUID
    reservation_id: UUID
    pending_only: bool = Field(strict=True)


@contextmanager
def locked(request, body):
    engine = database(request, STREAMS)
    tenant = str(body.tenant_id)
    if not os.getenv("PLANE_STORAGE_STREAM_TENANT_ID"):
        raise HTTPException(503, "Stream binding unavailable")
    if (tenant != os.environ["PLANE_STORAGE_STREAM_TENANT_ID"]
            or request.headers.getlist("x-tenant-id") != [tenant]):
        raise HTTPException(403, "Stream tenant mismatch")
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            db.execute(text("""SELECT set_config('app.current_tenant_id',:tenant,true),
                set_config('lock_timeout','100ms',true), set_config('statement_timeout','200ms',true)"""),
                {"tenant": tenant})
            params = body.model_dump()
            if not db.scalar(text("SELECT id FROM tenants WHERE id=:tenant_id FOR UPDATE"
                                  if isinstance(body, (Close, Cleanup)) else
                                  "SELECT id FROM tenants WHERE id=:tenant_id AND is_active FOR UPDATE"), params):
                raise HTTPException(403, "Stream tenant unavailable")
            if isinstance(body, Acquire) and not db.scalar(text("""
                SELECT enabled FROM stream_policies WHERE tenant_id=:tenant_id
                AND generation=:generation AND daily_bytes BETWEEN 391000 AND 32000000000 FOR UPDATE
            """), params):
                raise HTTPException(403, "Stream policy unavailable")
            params["closing"] = isinstance(body, Close)
            if isinstance(body, (Policy, Close)) and not db.scalar(text("""
                SELECT TRUE FROM stream_policies WHERE tenant_id=:tenant_id
                AND (NOT cleanup_only OR :closing)
                AND controller_id=:controller_id AND controller_until>clock_timestamp() FOR UPDATE
            """), params):
                raise HTTPException(409, "Stream controller unavailable")
            yield db, params
    except SQLAlchemyError:
        raise HTTPException(503, "Stream operation unavailable") from None


# No operation returns a bearer or its digest.
COLUMNS = """tenant_id, reservation_id, generation, room, principal, action, host(source_ip) AS source_ip,
             path, issued_at, expires_at, reserved_bytes, phase, media_session"""


def one(db, statement, params):
    row = db.execute(statement, params).mappings().one_or_none()
    if row is None:
        raise HTTPException(409, CONFLICT)
    return result(**jsonable_encoder(dict(row)))


def claim_controller(db, params, *, cleanup_only):
    params["cleanup_only"] = cleanup_only
    params["controller_id"] = uuid4()
    if not db.scalar(text("""
        UPDATE stream_policies
        SET cleanup_only=:cleanup_only, controller_id=:controller_id, controller_until=clock_timestamp()+interval '5 seconds'
        WHERE tenant_id=:tenant_id AND (controller_until IS NULL OR controller_until<=clock_timestamp())
        RETURNING controller_id
    """), params):
        raise HTTPException(409, "Stream controller already active")


@router.post("/acquire-cleanup")
def acquire_cleanup(body: Cleanup, request: Request):
    with locked(request, body) as (db, params):
        if not db.scalar(text("""
            SELECT TRUE FROM stream_policies p JOIN tenants t ON t.id=p.tenant_id
            WHERE p.tenant_id=:tenant_id AND (NOT p.enabled OR NOT t.is_active)
            FOR UPDATE OF p
        """), params):
            raise HTTPException(403, "Cleanup ownership unavailable")
        claim_controller(db, params, cleanup_only=True)
        return result(tenant_id=str(body.tenant_id), controller_id=str(params["controller_id"]),
                      sessions=open_sessions(db, params))


@router.post("/acquire")
def acquire(body: Acquire, request: Request):
    with locked(request, body) as (db, params):
        claim_controller(db, params, cleanup_only=False)
        return result(tenant_id=str(body.tenant_id), generation=str(body.generation),
                      controller_id=str(params["controller_id"]))


@router.post("/reserve")
def reserve(body: Reserve, request: Request):
    with locked(request, body) as (db, params):
        now = db.scalar(text("SELECT floor(extract(epoch FROM clock_timestamp()))::bigint"))
        deadline = min(body.expires_at, now + 3600, (now // 86400 + 1) * 86400)
        if body.action == "publish":
            path = f"stream/{body.tenant_id.hex}/{uuid4().hex}"
        else:
            publisher = db.execute(text("""
                SELECT path, expires_at FROM stream_sessions WHERE tenant_id=:tenant_id
                AND generation=:generation AND room=:room AND action='publish' AND phase=1
            """), params).one_or_none()
            if publisher is None:
                raise HTTPException(409, CONFLICT)
            path, deadline = publisher.path, min(deadline, publisher.expires_at)
        if deadline <= now:
            raise HTTPException(409, CONFLICT)
        params.update(path=path, issued_at=now, expires_at=deadline, reserved_bytes=(deadline-now)*391000)
        return one(db, text("""
            INSERT INTO stream_sessions (tenant_id,reservation_id,generation,room,principal,action,
                source_ip,token_hash,path,issued_at,expires_at,reserved_bytes)
            VALUES (:tenant_id,:reservation_id,:generation,:room,:principal,:action,
                CAST(:source_ip AS inet),:token_hash,:path,:issued_at,:expires_at,:reserved_bytes)
            RETURNING """ + COLUMNS), params)


PENDING = """tenant_id=:tenant_id AND generation=:generation AND path=:path AND token_hash=:token_hash
             AND phase=0 AND LEAST(expires_at, issued_at+10)>extract(epoch FROM clock_timestamp())"""


@router.post("/lookup")
def lookup(body: Lookup, request: Request):
    with locked(request, body) as (db, params):
        return one(db, text("SELECT " + COLUMNS + " FROM stream_sessions WHERE " + PENDING), params)


@router.post("/consume")
def consume(body: Consume, request: Request):
    with locked(request, body) as (db, params):
        return one(db, text("""
            UPDATE stream_sessions AS s SET phase=1, media_session=:media_session
            WHERE reservation_id=:reservation_id AND """ + PENDING + """
            AND (s.action='publish' OR EXISTS (
                SELECT FROM stream_sessions p WHERE p.tenant_id=s.tenant_id AND p.generation=s.generation
                AND p.path=s.path AND p.room=s.room AND p.action='publish' AND p.phase=1
                AND p.expires_at>=s.expires_at
            )) RETURNING """ + COLUMNS), params)


@router.post("/outstanding")
def outstanding(body: Policy, request: Request):
    with locked(request, body) as (db, params):
        # Only a successful controller poll renews ownership. Ordinary traffic
        # must never keep a dead controller alive.
        if not db.scalar(text("""
            UPDATE stream_policies SET controller_until=clock_timestamp()+interval '5 seconds'
            WHERE tenant_id=:tenant_id AND controller_id=:controller_id
            AND controller_until>clock_timestamp() RETURNING controller_id
        """), params):
            raise HTTPException(409, "Stream controller expired")
        # Include stale generations so the watchdog can terminate them.
        return result(tenant_id=str(body.tenant_id), sessions=open_sessions(db, params))


def open_sessions(db, params):
    rows = db.execute(text("SELECT " + COLUMNS + """ FROM stream_sessions
        WHERE tenant_id=:tenant_id AND phase<>2 LIMIT 23"""), params).mappings().all()
    if len(rows) > 22:
        raise HTTPException(409, CONFLICT)
    return jsonable_encoder([dict(r) for r in rows])


@router.post("/close")
def close(body: Close, request: Request):
    with locked(request, body) as (db, params):
        db.execute(text("""UPDATE stream_sessions SET phase=2
            WHERE tenant_id=:tenant_id AND reservation_id=:reservation_id
            AND (phase=0 OR (NOT :pending_only AND phase=1))"""), params)
        return result(**body.model_dump(mode="json"))
