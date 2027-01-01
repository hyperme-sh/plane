"""Current organization membership facts and atomic administrator changes."""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field, StrictBool, field_validator
from sqlalchemy import text

from hypermesh_service.data_credentials import USER_ORG_DIRECTORY, USER_MEMBERSHIP_WRITE
from hypermesh_service.directory_reads import DirectoryQuery, snapshot
from hypermesh_service.operator_bans import _scope, _SETUP_SUBJECT
from hypermesh_service.organization_directory import Detail
from hypermesh_service.organization_links import write
from hypermesh_service.private_data import result

router = APIRouter(prefix="/hypermesh/internal/user", include_in_schema=False)


class Actor(DirectoryQuery):
    subject: str = Field(min_length=1, max_length=512)

    @field_validator("subject")
    @classmethod
    def verified(cls, value):
        if not value.strip() or "\x00" in value or value == _SETUP_SUBJECT:
            raise ValueError("Verified identity required")
        return value


class Lookup(Actor, Detail):
    pass


class Purchases(Actor):
    purchase_only: Literal[True]
    organization_id: UUID | None


class Change(Lookup):
    user_id: UUID
    operation: Literal["set", "revoke"]
    role: Literal["admin", "member"]
    can_purchase_leases: StrictBool


def platform_id(db, subject):
    return db.scalar(text("""
        SELECT id FROM users WHERE tenant_id IS NULL AND keycloak_sub=:subject
          AND is_active AND deleted_at IS NULL FOR SHARE
    """), {"subject": subject})


def administrator(db, body):
    """Return whether the administrator can invite across organizations."""
    params = body.model_dump()
    network = db.scalar(text("""
        SELECT network_id FROM authority_tenants WHERE tenant_id=:tenant_id FOR SHARE
    """), params)
    if not network:
        raise HTTPException(403, "Current network required")
    _scope(db, network=network)
    params.update(network=network, platform=platform_id(db, body.subject))
    if not params["platform"] or not db.scalar(text("""
        SELECT enabled FROM authority_networks WHERE id=:network FOR SHARE
    """), params):
        raise HTTPException(403, "Current identity and network required")
    network_admin = db.scalar(text("""
        SELECT enabled FROM authority_network_admins
        WHERE network_id=:network AND user_id=:platform FOR SHARE
    """), params)
    _scope(db, body.tenant_id)
    if db.scalar(text("""
        SELECT EXISTS (SELECT FROM operator_bans
          WHERE tenant_id=:tenant_id AND subject_kind='user' AND lifted_at IS NULL
            AND (subject_id=:platform OR subject_id IN
                (SELECT id FROM users WHERE tenant_id=:tenant_id AND keycloak_sub=:subject)))
    """), params):
        raise HTTPException(403, "Current administrator required")
    if not db.scalar(text("""
        SELECT id FROM organizations WHERE tenant_id=:tenant_id AND id=:organization_id FOR SHARE
    """), params):
        raise HTTPException(404, "Organization not found")
    if network_admin or db.scalar(text("""
        SELECT u.id FROM users u JOIN roles r ON r.tenant_id=u.tenant_id AND r.id=u.role_id
        WHERE u.tenant_id=:tenant_id AND u.keycloak_sub=:subject AND u.is_active
          AND u.deleted_at IS NULL AND r.name='admin' FOR SHARE
    """), params):
        return True
    if not db.scalar(text("""
        SELECT m.user_id FROM identity_org_memberships m
        JOIN users u ON u.tenant_id=m.tenant_id AND u.id=m.user_id
        WHERE m.tenant_id=:tenant_id AND m.organization_id=:organization_id
          AND m.active AND m.role='admin' AND u.keycloak_sub=:subject
          AND u.is_active AND u.deleted_at IS NULL FOR SHARE
    """), params):
        raise HTTPException(403, "Current organization administrator required")
    return False


@router.post("/organization-member")
def member(body: Lookup | Purchases, request: Request):
    with snapshot(request, body.tenant_id, USER_ORG_DIRECTORY) as db:
        if isinstance(body, Purchases):
            # Two results suffice to distinguish an ambiguous billing selection.
            ids = db.scalars(text("""
                SELECT m.organization_id::text FROM identity_org_memberships m
                JOIN users u ON u.tenant_id=m.tenant_id AND u.id=m.user_id
                WHERE m.tenant_id=:tenant_id AND m.active AND m.can_purchase
                  AND u.keycloak_sub=:subject AND u.is_active AND u.deleted_at IS NULL
                  AND (CAST(:organization_id AS uuid) IS NULL OR m.organization_id=:organization_id)
                ORDER BY m.organization_id LIMIT 2
            """), body.model_dump()).all()
            return result(**body.model_dump(mode="json"), organizations=list(ids))
        row = db.execute(text("""
            SELECT m.user_id::text, m.role, m.can_purchase AS can_purchase_leases
            FROM identity_org_memberships m JOIN users u ON u.tenant_id=m.tenant_id AND u.id=m.user_id
            WHERE m.tenant_id=:tenant_id AND m.organization_id=:organization_id AND m.active
              AND u.keycloak_sub=:subject AND u.is_active AND u.deleted_at IS NULL
        """), body.model_dump()).mappings().one_or_none()
    return result(**body.model_dump(mode="json"), member=dict(row) if row else None)


@router.post("/organization-members")
def members(body: Lookup, request: Request):
    # Administrator checks lock grant rows, so use a transaction that permits FOR SHARE.
    with write(request, body.tenant_id, USER_ORG_DIRECTORY) as db:
        administrator(db, body)
        rows = db.execute(text("""
            SELECT user_id::text, role, can_purchase AS can_purchase_leases, active AS enabled
            FROM identity_org_memberships
            WHERE tenant_id=:tenant_id AND organization_id=:organization_id ORDER BY user_id
        """), body.model_dump()).mappings()
        return result(**body.model_dump(mode="json"), items=[dict(row) for row in rows])


@router.post("/organization-membership/change")
def change(body: Change, request: Request):
    params = body.model_dump()
    with write(request, body.tenant_id, USER_MEMBERSHIP_WRITE) as db:
        # Reciprocal edits must lock both profiles in the same order.
        profiles = db.execute(text("""
            SELECT id, keycloak_sub, is_active, deleted_at FROM users
            WHERE tenant_id=:tenant_id AND (id=:user_id OR keycloak_sub=:subject)
            ORDER BY id FOR UPDATE
        """), params)
        target = next((row for row in profiles if row.id == body.user_id), None)
        broad = administrator(db, body)
        if body.operation == "revoke":
            db.execute(text("""
                UPDATE identity_org_memberships SET active=false
                WHERE tenant_id=:tenant_id AND organization_id=:organization_id AND user_id=:user_id
            """), params)
        else:
            if not target or not target.keycloak_sub or not target.is_active or target.deleted_at is not None:
                raise HTTPException(404, "Active tenant identity unavailable")
            _scope(db)
            if not platform_id(db, target.keycloak_sub):
                raise HTTPException(404, "Active identity unavailable")
            _scope(db, body.tenant_id)
            if not broad and db.scalar(text("""
                SELECT bool_and(organization_id <> :organization_id)
                FROM identity_org_memberships WHERE tenant_id=:tenant_id AND user_id=:user_id AND active
            """), params):
                raise HTTPException(403, "Another org identity requires a separate authorized invitation")
            db.execute(text("""
                INSERT INTO identity_org_memberships
                    (tenant_id,organization_id,user_id,role,can_purchase,active)
                VALUES (:tenant_id,:organization_id,:user_id,:role,:can_purchase_leases,true)
                ON CONFLICT (organization_id,user_id) DO UPDATE
                SET role=excluded.role, can_purchase=excluded.can_purchase, active=true
            """), params)
    return result(**body.model_dump(mode="json"), enabled=body.operation == "set")


class KeyOwner(Actor):
    network_id: str = Field(min_length=1, max_length=255)
    organization_id: UUID | None
    request_id: UUID


@router.post("/key-owner")
def key_owner(body: KeyOwner, request: Request):
    """Return current facts in one snapshot. User owns operation and scope policy."""
    params = body.model_dump()
    with snapshot(request, body.tenant_id, USER_ORG_DIRECTORY) as db:
        if body.subject.startswith("apikey:") or not db.scalar(text("""
            SELECT EXISTS(SELECT FROM authority_tenants a JOIN tenants t ON t.id=a.tenant_id
                WHERE a.tenant_id=:tenant_id AND t.is_active
                AND a.network_id=:network_id)
        """), params):
            raise HTTPException(403, "Current network required")
        _scope(db, network=body.network_id)
        identity = db.execute(text("""
            SELECT u.id, EXISTS(SELECT FROM authority_network_admins a
                WHERE a.user_id=u.id AND a.network_id=n.id AND a.enabled) AS admin
            FROM users u CROSS JOIN authority_networks n
            WHERE u.tenant_id IS NULL AND u.keycloak_sub=:subject AND u.is_active
              AND u.deleted_at IS NULL AND n.id=:network_id AND n.enabled
              AND NOT EXISTS (SELECT FROM account_lifecycles WHERE subject=:subject)
              AND NOT EXISTS (SELECT FROM identity_retirements WHERE subject=:subject)
        """), params).mappings().one_or_none()
        if not identity:
            raise HTTPException(403, "Active identity required")
        _scope(db, body.tenant_id)
        params["platform"] = identity["id"]
        if db.scalar(text("""
            SELECT EXISTS(SELECT FROM operator_bans WHERE tenant_id=:tenant_id
                AND subject_kind='user' AND lifted_at IS NULL
                AND (subject_id=:platform OR subject_id IN
                    (SELECT id FROM users WHERE tenant_id=:tenant_id AND keycloak_sub=:subject)))
        """), params):
            raise HTTPException(403, "Active identity required")
        admin = identity["admin"]
        readable = purchase = False
        if body.organization_id is not None:
            row = db.execute(text("""
                SELECT coalesce(r.name='admin' OR m.role='admin',false) AS admin,
                    m.user_id IS NOT NULL AS member, coalesce(m.can_purchase,false) AS purchase
                FROM organizations o
                LEFT JOIN users u ON u.tenant_id=o.tenant_id AND u.keycloak_sub=:subject
                    AND u.is_active AND u.deleted_at IS NULL
                LEFT JOIN roles r ON r.id=u.role_id AND r.tenant_id=o.tenant_id
                LEFT JOIN identity_org_memberships m ON m.tenant_id=o.tenant_id
                    AND m.organization_id=o.id AND m.user_id=u.id AND m.active
                WHERE o.id=:organization_id AND o.tenant_id=:tenant_id
            """), params).mappings().one_or_none()
            if row is None:
                raise HTTPException(403, "Current organization required")
            admin = admin or row["admin"]
            readable = admin or row["member"]
            purchase = row["purchase"]
    return result(**body.model_dump(mode="json"), admin=admin, readable=readable, purchase=purchase)
