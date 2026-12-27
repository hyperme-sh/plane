"""Fixed TEST data operations. No caller-selected identities or permissions."""
import os
from uuid import UUID, uuid5

from controlplane_identity import startup
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from hypermesh_service.api_keys import transaction
from hypermesh_service.credential_guard import check_strength
from hypermesh_service.data_credentials import ACL_STARTUP, USER_STARTUP, authorize_data
from hypermesh_service.startup_lease import LEASE, ORG, OWNER, TENANT, database, matches_lease

router = APIRouter(prefix="/hypermesh/internal", include_in_schema=False)
USER = "/user/startup/"
ACL = "/acl/{tenant}/startup-listing/{person}"
SUBJECT = str(OWNER)
ORGS = {slug: uuid5(TENANT, "startup-nightly-organization:" + slug)
        for slug in ("fyberlabs", "hyperme.sh", "tennesseewindage")}


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mapping_sha256: str = Field(pattern="^[0-9a-f]{64}$")


class Bind(Command):
    subject: str


class Scope(Bind):
    tenant_id: UUID
    organization_id: UUID


def require(ok):
    if not ok:
        raise HTTPException(409, "Startup identity conflict")


def authorize(request, stamp, role=USER_STARTUP):
    authorize_data(request, role)
    check_strength(os.environ[role])
    if request.headers.getlist("x-tenant-id") != [str(TENANT)]:
        raise HTTPException(403, "Tenant required")
    try:
        database(os.environ)
        config = startup.load(os.environ["STARTUP_TEST_OWNER_CONFIG_FILE"])
    except (ValueError, OSError, KeyError):
        raise HTTPException(503, "Startup unavailable") from None
    binding = config["binding"]
    require(startup.fingerprint(config) == stamp and binding["version"] == 2
            and config["owner"]["tenant_id"] == str(TENANT)
            and config["owner"]["broker"]["audience"] == "controlplane-frontend"
            and binding["oidc"]["broker_subject"] == SUBJECT
            and binding["oidc"]["subject"] == "96259cb6-a67f-5d78-83ec-8f1cabc0eb44"
            and binding["platform_admin"] == {"spanopticon": True, "hyperme.sh": False}
            and binding["organizations"] == {
                slug: dict(tenant_id=str(TENANT), organization_id=str(org), roles=["admin", "owner"])
                for slug, org in ORGS.items()})


def create(db, params):
    db.execute(text("INSERT INTO tenants(id,name,is_active) VALUES (:tenant,'startup-nightly',true)"), params)
    db.execute(text("""
        INSERT INTO users(id,tenant_id,first_name,last_name,email,gender,is_active,sso_provider_id)
        VALUES (:owner,:tenant,'Startup','Owner',:email,'unspecified',true,:marker)
    """), params)
    for slug, org in ORGS.items():
        args = dict(params, slug=slug, org=org)
        db.execute(text("INSERT INTO organizations(id,tenant_id,legal_name) VALUES (:org,:tenant,:slug)"), args)
        db.execute(text("""
            INSERT INTO identity_org_memberships(tenant_id,organization_id,user_id,role,can_purchase,active)
            VALUES (:tenant,:org,:owner,'admin',false,true)
        """), args)


def current(db, stamp, *, provision=False, bind=False):
    params = dict(tenant=TENANT, owner=OWNER, marker="startup-nightly:" + stamp,
                  email=startup.TEST_OPERATOR_EMAIL, subject=SUBJECT)
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('startup-nightly',0))"))
    if provision and not db.execute(text("SELECT 1 FROM tenants WHERE id=:tenant"), params).scalar():
        create(db, params)
    row = db.execute(text("""
        SELECT u.keycloak_sub FROM users u JOIN tenants t ON t.id=u.tenant_id
        WHERE t.id=:tenant AND t.is_active AND t.name='startup-nightly'
          AND u.id=:owner AND u.email=:email AND u.sso_provider_id=:marker
          AND u.is_active AND u.deleted_at IS NULL FOR UPDATE
    """), params).first()
    require(row is not None and row[0] in (None, SUBJECT))
    memberships = db.execute(text("""
        SELECT o.legal_name,o.id FROM organizations o JOIN identity_org_memberships m
          ON o.id=m.organization_id AND o.tenant_id=m.tenant_id
        WHERE m.tenant_id=:tenant AND m.user_id=:owner AND m.role='admin'
          AND m.active AND NOT m.can_purchase FOR SHARE
    """), params).all()
    require(dict(memberships) == ORGS)
    if bind and row[0] is None:
        require(db.execute(text("""
            UPDATE users SET keycloak_sub=:subject WHERE tenant_id=:tenant AND id=:owner AND keycloak_sub IS NULL
        """), params).rowcount == 1)
        return SUBJECT
    return row[0]


def person(request, command, provision):
    authorize(request, command.mapping_sha256)
    with transaction(request, TENANT) as db:
        subject = current(db, command.mapping_sha256, provision=provision)
    return dict(schema_version=1, mapping_sha256=command.mapping_sha256, person_id=OWNER,
                tenant_id=TENANT, network_id="hyperme.sh", broker_subject=subject, status="reconciled",
                organizations=[dict(slug=slug, id=org, tenant_id=TENANT, roles=["admin", "owner"])
                               for slug, org in ORGS.items()])


@router.post(USER + "reconcile")
def reconcile(request: Request, command: Command):
    return person(request, command, True)


@router.post(USER + "status")
def status(request: Request, command: Command):
    return person(request, command, False)


@router.post(USER + "bind")
def bind(request: Request, command: Bind):
    authorize(request, command.mapping_sha256)
    require(command.subject == SUBJECT)
    with transaction(request, TENANT) as db:
        subject = current(db, command.mapping_sha256, bind=True)
    return dict(status="bound", person_id=OWNER, broker_subject=subject, mapping_sha256=command.mapping_sha256)


@router.post(USER + "scope")
def scope(request: Request, command: Scope):
    authorize(request, command.mapping_sha256)
    if command.subject != SUBJECT or command.tenant_id != TENANT or command.organization_id not in ORGS.values():
        return None
    with transaction(request, TENANT) as db:
        if current(db, command.mapping_sha256) != SUBJECT:
            return None
        params = dict(lease=LEASE, tenant=TENANT, owner=OWNER, org=ORG)
        lease = LEASE if command.organization_id == ORG and matches_lease(db, params) else None
    return dict(subject=SUBJECT, user_id=OWNER, network_id="hyperme.sh", tenant_id=TENANT,
                organization_id=command.organization_id, role="admin", can_purchase=False,
                generation="startup-v1", manifest_sha256=command.mapping_sha256, startup_lease_id=lease)


def listing(request, tenant, person, stamp, grant):
    authorize(request, stamp, ACL_STARTUP)
    require(tenant == TENANT and person == OWNER)
    params = dict(tenant=TENANT, principal="user:" + SUBJECT)
    with transaction(request, TENANT) as db:
        require(current(db, stamp) == SUBJECT)
        allowed = bool(db.execute(text("""
            SELECT 1 FROM acl_casbin_rules WHERE tenant_id=:tenant AND ptype='p'
              AND v0=:principal AND v1='/marketplace/listings' AND v2='create'
              AND v3 IS NULL AND v4 IS NULL AND v5 IS NULL FOR SHARE
        """), params).scalar())
        if grant and not allowed:
            db.execute(text("""
                INSERT INTO acl_casbin_rules(tenant_id,ptype,v0,v1,v2)
                VALUES (:tenant,'p',:principal,'/marketplace/listings','create')
            """), params)
            allowed = True
    return dict(tenant_id=TENANT, person_id=OWNER, mapping_sha256=stamp, allow=allowed)


@router.put(ACL)
def put_listing(request: Request, tenant: UUID, person: UUID, command: Command):
    return listing(request, tenant, person, command.mapping_sha256, True)


@router.get(ACL)
def get_listing(request: Request, tenant: UUID, person: UUID, mapping_sha256: str):
    return listing(request, tenant, person, mapping_sha256, False)
