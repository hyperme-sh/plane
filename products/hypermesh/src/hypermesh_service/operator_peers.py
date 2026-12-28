"""Persist operator peer metadata and audit records without contacting peers."""
import json
from contextlib import contextmanager
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import USER_PEER_READ, USER_PEER_WRITE
from hypermesh_service.directory_reads import DirectoryQuery
from hypermesh_service.operator_ban_api import operator_session_actor
from hypermesh_service.operator_bans import authorize_operator
from hypermesh_service.private_data import database, result

router = APIRouter(prefix="/hypermesh/internal/user/operator/peers", include_in_schema=False)


class Position(BaseModel):
    model_config = ConfigDict(extra="forbid")
    checked_at: AwareDatetime
    id: UUID


class PeerPage(DirectoryQuery):
    after: Position | None = None


class Save(DirectoryQuery):
    display_name: str = Field(min_length=1, max_length=256)
    base_url: str = Field(min_length=1, max_length=512)
    peer_tenant_id: str = Field(min_length=1, max_length=64)
    last_health_ok: StrictBool
    last_health_detail: str = Field(max_length=500)


@contextmanager
def _transaction(request, tenant, credential):
    engine = database(request, credential)
    actor = operator_session_actor(request, tenant)
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
            authorize_operator(db, tenant, actor)
            yield db, actor
    except PermissionError:
        raise HTTPException(403, "Current network administrator required") from None
    except SQLAlchemyError:
        raise HTTPException(503, "Operator peers unavailable") from None


@router.post("/list")
def list_peers(body: PeerPage, request: Request):
    cursor = body.after.model_dump() if body.after else dict(checked_at=None, id=None)
    with _transaction(request, body.tenant_id, USER_PEER_READ) as (db, _):
        rows = db.execute(text("""
            SELECT id, tenant_id, display_name, base_url, peer_tenant_id,
                   last_health_ok, last_health_detail, checked_at
            FROM operator_peers WHERE tenant_id=:tenant_id
              AND (CAST(:checked_at AS timestamptz) IS NULL OR (checked_at,id) > (:checked_at,:id))
            ORDER BY checked_at,id LIMIT 101
        """), dict(cursor, tenant_id=body.tenant_id)).mappings().all()
    return result(tenant_id=str(body.tenant_id), more=len(rows) > 100,
                  items=jsonable_encoder([dict(row) for row in rows[:100]]))


@router.post("/save")
def save_peer(body: Save, request: Request):
    params = dict(body.model_dump(), id=uuid4())
    with _transaction(request, body.tenant_id, USER_PEER_WRITE) as (db, actor):
        checked = db.scalar(text("""
            INSERT INTO operator_peers(id,tenant_id,display_name,base_url,peer_tenant_id,
                                       last_health_ok,last_health_detail,checked_at)
            VALUES (:id,:tenant_id,:display_name,:base_url,:peer_tenant_id,
                    :last_health_ok,:last_health_detail,now()) RETURNING checked_at
        """), params)
        db.execute(text("""
            INSERT INTO operator_audit(id,tenant_id,actor,action,target_kind,target_id,reason,detail,created_at)
            VALUES (:audit,:tenant_id,:actor,'peer_save','peer',:target,:display_name,CAST(:detail AS jsonb),now())
        """), dict(params, audit=uuid4(), actor=actor, target=str(params["id"]),
                   detail=json.dumps({"health": "up" if body.last_health_ok else "down"})))
    return result(**jsonable_encoder(dict(params, checked_at=checked)))
