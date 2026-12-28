"""Operator bans with independent tenant-session verification."""
from typing import Literal
from uuid import UUID

from controlplane_identity.security.tenant_session_jwt import try_decode_tenant_session_jwt
from fastapi import APIRouter, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from hypermesh_service import operator_bans
from hypermesh_service.data_credentials import BAN_HISTORY, BAN_WRITE
from hypermesh_service.private_data import database, result

router = APIRouter(prefix="/hypermesh/internal/user/bans")


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID
    reason: str = Field(min_length=1, max_length=2000)

    @field_validator("reason")
    @classmethod
    def require_reason(cls, value):
        if not value.strip():
            raise ValueError("Reason required")
        return value.strip()


class Create(Change):
    subject_kind: Literal["user", "group", "device"]
    subject_id: UUID
    subject_label: str | None = Field(default=None, max_length=512)


def operator_session_actor(request, tenant):
    sessions = request.headers.getlist("x-operator-session")
    if len(sessions) != 1 or not sessions[0] or "," in sessions[0]:
        raise HTTPException(403, "Operator session required")
    claims = try_decode_tenant_session_jwt(sessions[0]) or {}
    subject = claims.get("sub")
    if (not isinstance(subject, str) or not subject.strip() or subject != subject.strip()
            or len(subject) > 512 or subject.startswith("apikey:")):
        raise HTTPException(403, "Human tenant session required")
    keys = ("tenant_id", "https://spanopticon.dev/tenant_id", "https://panopticon.dev/tenant_id")
    tenants = [claims[key] for key in keys if key in claims]
    if (not tenant.int or request.headers.getlist("x-tenant-id") != [str(tenant)]
            or not tenants or any(value != str(tenant) for value in tenants)):
        raise HTTPException(403, "Tenant mismatch")
    return subject


def _write(request, body, operation, *args):
    engine = database(request, BAN_WRITE)
    actor = operator_session_actor(request, body.tenant_id)
    try:
        row = operation(engine, body.tenant_id, actor, body.reason, *args)
    except PermissionError:
        raise HTTPException(403, "Current network administrator required") from None
    except LookupError:
        raise HTTPException(404, "Active ban not found") from None
    except IntegrityError as exc:
        if getattr(getattr(exc.orig, "diag", None), "constraint_name", None) == "uq_operator_bans_active":
            raise HTTPException(409, "Subject already banned") from None
        raise HTTPException(503, "Ban change unavailable") from None
    except SQLAlchemyError:
        raise HTTPException(503, "Ban change unavailable") from None
    return result(**jsonable_encoder(row))


@router.post("")
def create(body: Create, request: Request):
    if not body.subject_id.int:
        raise HTTPException(422, "Nonzero subject required")
    return _write(request, body, operator_bans.create_ban,
                  body.subject_kind, body.subject_id, body.subject_label)


@router.post("/{ban_id}/lift")
def lift(ban_id: UUID, body: Change, request: Request):
    if not ban_id.int:
        raise HTTPException(422, "Nonzero ban required")
    return _write(request, body, operator_bans.lift_ban, ban_id)


class Position(BaseModel):
    model_config = ConfigDict(extra="forbid")
    created_at: AwareDatetime
    id: UUID


class History(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID
    subject_kind: str | None = Field(default=None, max_length=16)
    subject_id: UUID | None = None
    after: Position | None = None


@router.post("/history")
def history(body: History, request: Request):
    engine = database(request, BAN_HISTORY)
    actor = operator_session_actor(request, body.tenant_id)
    try:
        with engine.begin() as db:
            rows = operator_bans.history(db, actor, body.model_dump())
    except PermissionError:
        raise HTTPException(403, "Current network administrator required") from None
    except SQLAlchemyError:
        raise HTTPException(503, "Ban history unavailable") from None
    return result(tenant_id=str(body.tenant_id), items=jsonable_encoder(rows[:100]), more=len(rows) > 100)
