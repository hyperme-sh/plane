"""Plane transactions for support-initiated tenant directory changes."""
import json
from contextlib import contextmanager
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import USER_OPERATOR_AUDIT, USER_OPERATOR_DIRECTORY, USER_OPERATOR_EDIT
from hypermesh_service.directory_reads import DirectoryQuery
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
def audited_action(request, body, action, detail, kind, target):
    engine = database(request, USER_OPERATOR_EDIT)
    actor = operator_session_actor(request, body.tenant_id)
    if not body.reason.strip():
        raise HTTPException(422, "Reason required")
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
            authorize_operator(db, body.tenant_id, actor)
            params = dict(body.model_dump(), actor=actor)
            yield db, params
            db.execute(text("""
                INSERT INTO operator_audit(id, tenant_id, actor, action, target_kind, target_id,
                                           reason, detail, created_at)
                VALUES (:id, :tenant_id, :actor, :action, :kind, :target, :reason,
                        CAST(:detail AS jsonb), now())
            """), dict(params, id=uuid4(), action=action, kind=kind, target=target, detail=json.dumps(detail)))
    except PermissionError:
        raise HTTPException(403, "Current network administrator required") from None
    except SQLAlchemyError:
        raise HTTPException(503, "Operator edit unavailable") from None


@contextmanager
def edit(request, body, action, detail):
    with audited_action(request, body, action, detail, "user", str(body.user_id)) as (db, params):
        if not db.scalar(text("""
            SELECT id FROM users WHERE tenant_id=:tenant_id AND id=:user_id
            AND deleted_at IS NULL FOR UPDATE
        """), params):
            raise HTTPException(404, "User not found")
        yield db, params


class Suspension(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    tenant_id: UUID
    subject_kind: Literal["device", "contract"]
    subject_id: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=1)
    verb: str


@router.post("/suspend")
def record_suspension(body: Suspension, request: Request):
    allowed = {"device": {"sell_pause", "schedule_hold"}, "contract": {"suspend", "stop", "refund"}}
    if body.verb not in allowed[body.subject_kind]:
        raise HTTPException(422, "Invalid suspension verb")
    with audited_action(request, body, "suspend", {"verb": body.verb},
                        body.subject_kind, body.subject_id) as (db, params):
        count = db.scalar(text("SELECT count(*) FROM operator_bans WHERE tenant_id=:tenant_id"), params)
    return result(tenant_id=str(body.tenant_id), ban_rows=count,
                  suspend=body.model_dump(include={"subject_kind", "subject_id", "verb"}))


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


@router.post("/soft-delete")
def soft_delete(body: Edit, request: Request):
    with edit(request, body, "soft_delete", {}) as (db, params):
        deleted_at = db.execute(text("""
            UPDATE users SET deleted_at=now(), updated_at=now(), is_active=false
            WHERE tenant_id=:tenant_id AND id=:user_id AND deleted_at IS NULL
            RETURNING deleted_at
        """), params).scalar_one()
        banned = db.scalar(text("""
            SELECT EXISTS (SELECT FROM operator_bans
                WHERE tenant_id=:tenant_id AND subject_kind='user'
                  AND subject_id=:user_id AND lifted_at IS NULL)
        """), params)
    return result(tenant_id=str(body.tenant_id), user_id=str(body.user_id),
                  deleted_at=deleted_at.isoformat(), banned=banned)


@router.post("/model-preference/clear")
def clear_model_preference(body: Edit, request: Request):
    with edit(request, body, "clear_model_preference", {}) as (db, params):
        db.execute(text("""
            UPDATE user_preferences
            SET preferences = preferences - 'model_name', updated_at = now()
            WHERE tenant_id = :tenant_id AND user_id = :user_id
              AND jsonb_typeof(preferences) = 'object' AND preferences ? 'model_name'
        """), params)
    return result(tenant_id=str(body.tenant_id), user_id=str(body.user_id), model_name=None)


class OperatorPage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID
    limit: int = Field(strict=True, ge=1, le=200)
    offset: int = Field(strict=True, ge=0, le=2**63 - 1)


@router.post("/audit")
def list_audit(body: OperatorPage, request: Request):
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


class DirectorySearch(OperatorPage):
    q: str | None = Field(default=None, max_length=256)


@contextmanager
def _directory_snapshot(request, tenant):
    engine = database(request, USER_OPERATOR_DIRECTORY)
    actor = operator_session_actor(request, tenant)
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
            authorize_operator(db, tenant, actor)
            yield db, actor
    except PermissionError:
        raise HTTPException(403, "Current network administrator required") from None
    except SQLAlchemyError:
        raise HTTPException(503, "Operator directory unavailable") from None


class ResetRecipient(DirectoryQuery):
    user_id: UUID
    email: str = Field(min_length=3, max_length=512)


@router.post("/reset-recipient")
def reset_recipient(body: ResetRecipient, request: Request):
    with _directory_snapshot(request, body.tenant_id) as (db, _):
        row = db.execute(text("""
            SELECT email, is_active, keycloak_sub FROM users
            WHERE tenant_id=:tenant_id AND id=:user_id AND deleted_at IS NULL
        """), body.model_dump()).one_or_none()
        if row is None:
            raise HTTPException(404, "User not found")
        if (not row.is_active or not (row.keycloak_sub or "").strip() or not row.email
                or row.email.strip().casefold() != body.email.strip().casefold()):
            raise HTTPException(409, "Password reset identity mismatch")
    return result(tenant_id=str(body.tenant_id), user_id=str(body.user_id), email=row.email)


@router.post("/reset-mail-audit")
def reset_mail_audit(body: Edit, request: Request):
    with edit(request, body, "mail", {"kind": "password_reset", "provider": "keycloak"}):
        return result(tenant_id=str(body.tenant_id), user_id=str(body.user_id), recorded=True)


@router.post("/users")
def search_users(body: DirectorySearch, request: Request):
    term = (body.q or "").strip()
    params = dict(body.model_dump(), term=f"%{term}%" if term else None)
    with _directory_snapshot(request, body.tenant_id) as (db, _):
        rows = db.execute(text("""
            WITH matches AS (
                SELECT id, tenant_id, email, first_name, last_name, gender, is_active,
                       deleted_at, sociacl_attributes, role_id
                FROM users WHERE tenant_id=:tenant_id AND deleted_at IS NULL
                  AND (CAST(:term AS text) IS NULL OR email ILIKE :term
                       OR first_name ILIKE :term OR last_name ILIKE :term)
            ), page AS (
                SELECT * FROM matches ORDER BY email, id LIMIT :limit OFFSET :offset
            )
            SELECT counts.total, page.*, CASE WHEN b.id IS NOT NULL THEN jsonb_build_object(
                'id', b.id, 'tenant_id', b.tenant_id, 'subject_kind', b.subject_kind,
                'subject_id', b.subject_id, 'subject_label', b.subject_label, 'reason', b.reason,
                'created_at', b.created_at, 'created_by', b.created_by, 'lifted_at', b.lifted_at,
                'lifted_by', b.lifted_by, 'lift_reason', b.lift_reason) END AS active_ban
            FROM (SELECT count(*) AS total FROM matches) counts
            LEFT JOIN page ON true
            LEFT JOIN operator_bans b ON b.tenant_id=page.tenant_id AND b.subject_id=page.id
                AND b.subject_kind='user' AND b.lifted_at IS NULL
            ORDER BY page.email, page.id
        """), params).mappings().all()
    items = [{k: v for k, v in row.items() if k != "total"} for row in rows if row["id"] is not None]
    return result(**body.model_dump(mode="json"), total=rows[0]["total"], items=jsonable_encoder(items))


@router.post("/organizations")
def search_organizations(body: DirectorySearch, request: Request):
    from hypermesh_service.organization_directory import organization_page

    with _directory_snapshot(request, body.tenant_id) as (db, _):
        return organization_page(db, body)


@router.post("/authority")
def console_authority(body: DirectoryQuery, request: Request):
    """Confirm the current operator for console metadata, without granting a reusable capability."""
    with _directory_snapshot(request, body.tenant_id) as (_, actor):
        return result(tenant_id=str(body.tenant_id), subject=actor)
