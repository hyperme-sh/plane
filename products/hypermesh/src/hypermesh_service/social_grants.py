"""Destination-specific consent for the Spanopticon outbound connector."""
import os
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import SOCIAL
from hypermesh_service.private_data import database, result

router = APIRouter(prefix="/hypermesh/internal/social-grants")


class Grant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant: UUID
    principal: str = Field(pattern=r"^[A-Za-z0-9_-]{64}[.][A-Za-z0-9_-]{64}$")
    destination: Literal["farcaster", "atproto", "nostr"]
    account: UUID
    grant: UUID


class Consent(Grant):
    expires: int = Field(strict=True, gt=0, le=253402300799)


BOUND = """
    tenant_id=:tenant AND grant_id=:grant AND principal=:principal
    AND destination=:destination AND account_ref=:account
"""


def record(db, params):
    saved = db.scalar(text("""
        INSERT INTO social_post_grants (tenant_id,grant_id,principal,destination,account_ref,expires_at)
        SELECT :tenant,:grant,:principal,:destination,:account,to_timestamp(:expires)
        WHERE to_timestamp(:expires) > clock_timestamp()
          AND to_timestamp(:expires) <= clock_timestamp() + interval '30 days'
        ON CONFLICT (tenant_id,grant_id) DO NOTHING RETURNING grant_id
    """), params)
    if not saved and not db.scalar(text("""
        SELECT grant_id FROM social_post_grants WHERE """ + BOUND + """
        AND expires_at=to_timestamp(:expires) AND revoked_at IS NULL AND expires_at>clock_timestamp()
    """), params):
        raise HTTPException(409, "Consent expired or conflicting")
    return result(grant=str(params["grant"]))


def revoke(db, params):
    updated = db.execute(text("""
        UPDATE social_post_grants SET revoked_at=coalesce(revoked_at,clock_timestamp())
        WHERE """ + BOUND), params)
    if updated.rowcount != 1:
        raise HTTPException(404, "Unknown grant")
    return result(ok=True)


def check(db, params):
    active = db.scalar(text("""
        SELECT grant_id FROM social_post_grants WHERE """ + BOUND + """
        AND revoked_at IS NULL AND expires_at>clock_timestamp()
    """), params)
    return result(allowed=active is not None)


def execute(request, body, operation):
    engine = database(request, SOCIAL)
    if str(body.tenant) != os.getenv("PLANE_SOCIAL_TENANT_ID") or not all(
        value.int for value in (body.tenant, body.account, body.grant)
    ):
        raise HTTPException(403, "Invalid connector scope")
    try:
        with engine.begin() as db:
            params = body.model_dump()
            db.execute(text("SET LOCAL lock_timeout = '1s'"))
            db.execute(text("SELECT set_config('app.current_tenant_id',:id,true)"), {"id": str(body.tenant)})
            if not db.scalar(text("SELECT id FROM tenants WHERE id=:tenant AND is_active FOR UPDATE"), params):
                raise HTTPException(403, "Inactive tenant")
            db.execute(text("DELETE FROM social_post_grants WHERE tenant_id=:tenant AND expires_at<=now()"), params)
            return operation(db, params)
    except SQLAlchemyError:
        raise HTTPException(503, "Consent unavailable") from None


@router.post("/consent")
def consent(request: Request, body: Consent):
    return execute(request, body, record)


@router.post("/revoke")
def withdraw(request: Request, body: Grant):
    return execute(request, body, revoke)


@router.post("/check")
def permission(request: Request, body: Grant):
    return execute(request, body, check)
