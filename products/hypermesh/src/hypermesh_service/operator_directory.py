"""Plane transactions for support-initiated tenant directory changes."""
import json
from contextlib import contextmanager
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import USER_OPERATOR_AUDIT, USER_OPERATOR_EDIT
from hypermesh_service.operator_ban_api import operator_session_actor
from hypermesh_service.operator_bans import authorize_operator
from hypermesh_service.private_data import database, result
from hypermesh_service.user_memberships import Change, publish

router = APIRouter(prefix="/hypermesh/internal/user/operator", include_in_schema=False)


class Edit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID
    user_id: UUID
    reason: str = Field(min_length=1, max_length=2000)


class Membership(Edit):
    group_name: str = Field(min_length=1, max_length=255)
    op: Literal["add", "remove"]


class Role(Edit):
    role_id: UUID


@contextmanager
def edit(request, body, action, detail):
    engine = database(request, USER_OPERATOR_EDIT)
    actor = operator_session_actor(request, body.tenant_id)
    if not body.reason.strip():
        raise HTTPException(422, "Reason required")
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
            authorize_operator(db, body.tenant_id, actor)
            params = dict(body.model_dump(), actor=actor)
            if not db.scalar(text("""
                SELECT id FROM users WHERE tenant_id=:tenant_id AND id=:user_id
                AND deleted_at IS NULL FOR UPDATE
            """), params):
                raise HTTPException(404, "User not found")
            yield db, params
            db.execute(text("""
                INSERT INTO operator_audit(id, tenant_id, actor, action, target_kind, target_id,
                                           reason, detail, created_at)
                VALUES (:id, :tenant_id, :actor, :action, 'user', :target, :reason,
                        CAST(:detail AS jsonb), now())
            """), dict(params, id=uuid4(), action=action, target=str(body.user_id), detail=json.dumps(detail)))
    except PermissionError:
        raise HTTPException(403, "Current network administrator required") from None
    except SQLAlchemyError:
        raise HTTPException(503, "Operator edit unavailable") from None


@router.post("/membership")
def membership(body: Membership, request: Request):
    detail = dict(group=body.group_name, op=body.op)
    with edit(request, body, "membership", detail) as (db, params):
        group = db.scalar(text("""
            SELECT id FROM groups WHERE tenant_id=:tenant_id AND name=:group_name FOR SHARE
        """), params)
        if group is None:
            raise HTTPException(409, "Group not found")
        if body.op == "add":
            statement = text("""
                INSERT INTO user_group_memberships (id, tenant_id, user_id, group_id)
                VALUES (:id, :tenant_id, :user_id, :group_id)
                ON CONFLICT (user_id, group_id) DO NOTHING RETURNING id
            """)
        else:
            statement = text("""
                DELETE FROM user_group_memberships
                WHERE tenant_id=:tenant_id AND user_id=:user_id AND group_id=:group_id RETURNING id
            """)
        changed = db.scalar(statement, dict(params, id=uuid4(), group_id=group))
        if changed is not None:
            publish(db, Change(tenant_id=body.tenant_id, user_id=body.user_id, group_id=group,
                               operation=body.op, actor_id=None), changed)
    return result(tenant_id=str(body.tenant_id), user_id=str(body.user_id), **detail)


@router.post("/role")
def role(body: Role, request: Request):
    detail = dict(role_id=str(body.role_id))
    with edit(request, body, "role", detail) as (db, params):
        if not db.scalar(text("SELECT id FROM roles WHERE tenant_id=:tenant_id AND id=:role_id FOR SHARE"), params):
            raise HTTPException(409, "Role not found")
        db.execute(text("""
            UPDATE users SET role_id=:role_id, updated_at=now() WHERE tenant_id=:tenant_id AND id=:user_id
        """), params)
    return result(tenant_id=str(body.tenant_id), user_id=str(body.user_id), **detail)


class AuditPage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID
    limit: int = Field(strict=True, ge=1, le=200)
    offset: int = Field(strict=True, ge=0, le=2**63 - 1)


@router.post("/audit")
def list_audit(body: AuditPage, request: Request):
    engine = database(request, USER_OPERATOR_AUDIT)
    actor = operator_session_actor(request, body.tenant_id)
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
            authorize_operator(db, body.tenant_id, actor)
            rows = db.execute(text("""
                SELECT id, tenant_id, actor, action, target_kind, target_id, reason, created_at, detail
                FROM operator_audit WHERE tenant_id=:tenant_id
                ORDER BY created_at DESC, id DESC LIMIT :limit OFFSET :offset
            """), body.model_dump()).mappings()
            items = [dict(row, id=str(row["id"]), tenant_id=str(row["tenant_id"]),
                          created_at=row["created_at"].isoformat()) for row in rows]
    except PermissionError:
        raise HTTPException(403, "Current network administrator required") from None
    except SQLAlchemyError:
        raise HTTPException(503, "Operator audit unavailable") from None
    return result(**body.model_dump(mode="json"), items=items)
