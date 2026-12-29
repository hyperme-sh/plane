"""Narrow service operations. Each route has an independent bearer credential."""
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import (
    JOURNAL_ACCESS_ENV as JOURNAL_ACCESS_ENV, SOURCE_ACCESS_ENV as SOURCE_ACCESS_ENV,
    BANS, HOST_TENANT, KEYRING, PAYER, PAYMENT, REPLAY, RESET, STATUS, USER_MEMBERSHIP, WEBHOOK, authorize_data,
)

router = APIRouter(prefix="/hypermesh/internal")


def database(request, name):
    authorize_data(request, name)
    engine = getattr(getattr(request.app.state, "hm_persist", None), "engine", None)
    if engine is None:
        raise HTTPException(503, "Persistence unavailable")
    return engine


def result(**values):
    return JSONResponse(values, headers={"Cache-Control": "no-store"})


class Subject(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject: str = Field(min_length=1, max_length=512)


def status_read(request, subject):
    engine = database(request, STATUS)
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            # A role subject to row filtering must fail instead of returning a false negative.
            db.execute(text("SET LOCAL row_security = off"))
            blocked = db.scalar(text("""
                SELECT EXISTS(SELECT 1 FROM account_lifecycles WHERE subject=:subject)
                    OR EXISTS(SELECT 1 FROM identity_retirements WHERE subject=:subject)
            """), {"subject": subject})
            if type(blocked) is not bool:
                raise HTTPException(503, "Status unavailable")
            return blocked
    except SQLAlchemyError:
        raise HTTPException(503, "Status unavailable") from None


@router.get("/user/status/ready")
def status_ready(request: Request):
    status_read(request, None)
    return result(ready=True)


@router.post("/user/status")
def user_status(body: Subject, request: Request):
    if not body.subject.strip() or body.subject.startswith("apikey:"):
        raise HTTPException(422, "A person subject is required")
    return result(blocked=status_read(request, body.subject))


class Challenge(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    request_hash: str = Field(pattern="^[0-9a-f]{64}$")
    consumed_at: int = Field(ge=0, le=9007199254740991)
    timeout_ms: int = Field(ge=1, le=5000)


@router.post("/acl/checkpoints/consume")
def consume(body: Challenge, request: Request):
    engine = database(request, REPLAY)
    try:
        with engine.begin() as db:
            db.execute(text("SET LOCAL synchronous_commit = on"))
            db.execute(text("""
                SELECT set_config('lock_timeout', :timeout, true),
                       set_config('statement_timeout', :timeout, true)
            """), {"timeout": f"{body.timeout_ms}ms"})
            inserted = db.scalar(text("""
                INSERT INTO sociacl_checkpoint_requests(request_hash,consumed_at)
                VALUES (:request_hash,:consumed_at) ON CONFLICT DO NOTHING RETURNING request_hash
            """), body.model_dump(exclude={"timeout_ms"}))
            if inserted != body.request_hash:
                raise HTTPException(409, "Checkpoint already consumed")
    except SQLAlchemyError:
        raise HTTPException(503, "Checkpoint unavailable") from None
    return result(consumed=True, request_hash=inserted)


@router.get("/payments/{tenant}/provider-settings")
def payment_settings(tenant: UUID, request: Request):
    engine = database(request, PAYMENT)
    if not tenant.int:
        raise HTTPException(422, "Tenant required")
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"),
                       {"tenant": str(tenant)})
            rows = db.execute(text("""
                SELECT provider_secret_key FROM payment_provider_settings
                WHERE tenant_id=:tenant LIMIT 2
            """), {"tenant": tenant}).all()
            if len(rows) > 1:
                raise HTTPException(409, "Ambiguous provider settings")
    except SQLAlchemyError:
        raise HTTPException(503, "Settings unavailable") from None
    return result(tenant_id=str(tenant), configured=bool(rows), key=rows[0][0] if rows else None)


class ResetTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID
    user_id: UUID
    email: str = Field(min_length=3, max_length=512)


def reset_lookup(request, body):
    engine = database(request, RESET)
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            db.execute(text("SET LOCAL statement_timeout='2000ms'"))
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"),
                       {"tenant": str(body.tenant_id)})
            row = db.execute(text("""
                SELECT u.keycloak_sub, u.email FROM users u
                JOIN tenants t ON t.id = u.tenant_id
                WHERE u.id=:user AND t.id=:tenant AND t.is_active
                  AND u.is_active AND u.deleted_at IS NULL
            """), {"user": body.user_id, "tenant": body.tenant_id}).one_or_none()
    except SQLAlchemyError:
        raise HTTPException(503, "Reset lookup unavailable") from None
    return row


@router.get("/user/reset-target/ready")
def reset_ready(request: Request):
    reset_lookup(request, ResetTarget(tenant_id=UUID(int=0), user_id=UUID(int=0), email="n/a"))
    return result(ready=True)


@router.post("/user/reset-target")
def reset_target(request: Request, body: ResetTarget):
    if not body.tenant_id.int or not body.user_id.int or not body.email.strip():
        raise HTTPException(422, "Reset target required")
    row = reset_lookup(request, body)
    if (row is None or not row[0] or not row[0].strip()
            or row[1].strip().casefold() != body.email.strip().casefold()):
        raise HTTPException(409, "Reset target mismatch")
    return result(tenant_id=str(body.tenant_id), user_id=str(body.user_id),
                  subject=row[0], email=row[1])


class KeyringPrincipal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    principal: str = Field(pattern=r"^[A-Za-z0-9_-]{64}[.][A-Za-z0-9_-]{64}$")


class Observation(KeyringPrincipal):
    head: int = Field(ge=0, le=9007199254740991)


class KeyringChange(Observation):
    kind: str = Field(pattern="^(recovery|wraps)$")
    expected_generation: int = Field(ge=0, le=9007199254740991)
    ciphertext: str = Field(max_length=16777216, pattern="^([0-9a-f]{2})*$")


def keyring_row(db, body):
    args = {"principal": body.principal}
    changing = isinstance(body, Observation)
    if changing:
        db.execute(text("""
            INSERT INTO sociacl_keyring_state(principal) VALUES (:principal)
            ON CONFLICT (principal) DO NOTHING
        """), args)
    columns = """
        SELECT head_floor, recovery_generation, wrap_generation, recovery, wraps
        FROM sociacl_keyring_state WHERE principal=:principal
    """
    row = db.execute(text(columns + (" FOR UPDATE" if changing else "")), args).mappings().one_or_none()
    if not changing:
        return row
    if row is None or body.head < row["head_floor"]:
        raise HTTPException(409, "Stale keyring head")
    args["head"] = body.head
    db.execute(text("""
        UPDATE sociacl_keyring_state SET head_floor=:head WHERE principal=:principal
    """), args)
    if isinstance(body, KeyringChange):
        generation = row["recovery_generation" if body.kind == "recovery" else "wrap_generation"]
        if generation != body.expected_generation or generation == 9007199254740991:
            # Return normally to commit the verified floor even on generation conflict.
            return None
        args["payload"] = bytes.fromhex(body.ciphertext)
        statement = """
            UPDATE sociacl_keyring_state SET recovery=:payload,
                recovery_generation=recovery_generation+1 WHERE principal=:principal
        """ if body.kind == "recovery" else """
            UPDATE sociacl_keyring_state SET wraps=:payload,
                wrap_generation=wrap_generation+1 WHERE principal=:principal
        """
        db.execute(text(statement), args)
    return db.execute(text(columns), args).mappings().one()


def keyring_operation(body, request):
    engine = database(request, KEYRING)
    try:
        with engine.begin() as db:
            row = keyring_row(db, body)
    except SQLAlchemyError:
        raise HTTPException(503, "Keyring unavailable") from None
    if row is None:
        if isinstance(body, Observation):
            raise HTTPException(409, "Keyring generation conflict")
        return result(principal=body.principal, state=None)
    state = dict(row)
    for field in ("recovery", "wraps"):
        state[field] = bytes(state[field]).hex()
    return result(principal=body.principal, state=state)


@router.post("/acl/keyring/read")
def keyring_read(body: KeyringPrincipal, request: Request):
    return keyring_operation(body, request)


@router.post("/acl/keyring/observe")
def keyring_observe(body: Observation, request: Request):
    return keyring_operation(body, request)


@router.post("/acl/keyring/change")
def keyring_change(body: KeyringChange, request: Request):
    return keyring_operation(body, request)


class PayerLookup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject: str = Field(min_length=1, max_length=512)


def payer_binding(db, tenant, subject):
    marker = subject
    if subject.startswith("apikey:"):
        try:
            key_id = UUID(subject[7:])
        except ValueError:
            return None
        marker = db.scalar(text("""
            SELECT created_by_sub FROM api_keys WHERE id=:key AND tenant_id=:tenant
        """), {"key": key_id, "tenant": tenant})
        if not marker or "@" in marker or marker.startswith("apikey:"):
            return None
    try:
        local_id = UUID(marker)
    except ValueError:
        local_id = None
    rows = db.execute(text("""
        SELECT id,keycloak_sub FROM users WHERE tenant_id=:tenant
        AND (id=CAST(:id AS uuid) OR keycloak_sub=:marker) LIMIT 2
    """), {"tenant": tenant, "id": local_id, "marker": marker}).all()
    if not rows:
        return None
    if len(rows) != 1 or not rows[0][1] or not rows[0][1].strip() or rows[0][1].startswith("apikey:"):
        raise HTTPException(409, "Ambiguous payer identity")
    return rows[0]


@router.post("/payments/{tenant}/payer")
def payer(tenant: UUID, body: PayerLookup, request: Request):
    engine = database(request, PAYER)
    if not tenant.int or not body.subject.strip() or body.subject != body.subject.strip():
        raise HTTPException(422, "Payer identity required")
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"),
                       {"tenant": str(tenant)})
            row = payer_binding(db, tenant, body.subject)
    except SQLAlchemyError:
        raise HTTPException(503, "Payer lookup unavailable") from None
    return result(tenant_id=str(tenant), actor=body.subject,
                  user_id=str(row[0]) if row else None, subject=row[1] if row else None)


def _webhook_binding(db, tenant):
    db.execute(text("SELECT set_config('app.current_tenant_id',:id,true)"), {"id": str(tenant)})
    rows = db.execute(text("""
        SELECT webhook_secret FROM payment_provider_settings
        WHERE tenant_id=:tenant AND length(webhook_secret)>0 LIMIT 2
    """), {"tenant": tenant}).all()
    if len(rows) > 1:
        raise HTTPException(409, "Ambiguous webhook settings")
    if not rows:
        return None
    secret = rows[0][0]
    if not secret.isascii() or not secret.isprintable() or secret != secret.strip() or len(secret) > 1024:
        raise HTTPException(503, "Invalid webhook settings")
    return {"tenant_id": str(tenant), "secret": secret}


@router.get("/payments/webhook-settings")
def webhook_settings(request: Request, tenant: UUID | None = None, after: UUID | None = None):
    engine = database(request, WEBHOOK)
    if (tenant and after) or (tenant and not tenant.int) or (after and not after.int):
        raise HTTPException(422, "Invalid webhook scope")
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            db.execute(text("SET LOCAL statement_timeout='2000ms'"))
            if tenant:
                tenants = [tenant]
            else:
                tenants = db.scalars(text("""
                    SELECT id FROM tenants WHERE id > :after ORDER BY id LIMIT 65
                """), {"after": after or UUID(int=0)}).all()
            bindings = []
            for identifier in tenants[:64]:
                binding = _webhook_binding(db, identifier)
                if binding:
                    bindings.append(binding)
    except SQLAlchemyError:
        raise HTTPException(503, "Webhook settings unavailable") from None
    return result(bindings=bindings, next_after=str(tenants[63]) if len(tenants) > 64 else None)


class BanQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    tenant_id: UUID
    users: list[UUID] = Field(max_length=16)
    groups: list[UUID] = Field(max_length=16)
    devices: list[UUID] = Field(max_length=16)


@router.post("/user/active-ban")
def active_ban(body: BanQuery, request: Request):
    engine = database(request, BANS)
    if request.headers.getlist("x-tenant-id") != [str(body.tenant_id)]:
        raise HTTPException(403, "Tenant mismatch")
    if not all(key.int for key in (body.tenant_id, body.request_id, *body.users, *body.groups, *body.devices)):
        raise HTTPException(422, "Nonzero identifiers required")
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"),
                       {"tenant": str(body.tenant_id)})
            banned = db.scalar(text("""
                SELECT EXISTS (
                    SELECT 1 FROM operator_bans b
                    WHERE b.tenant_id=t.id AND b.lifted_at IS NULL AND (
                        (b.subject_kind='user' AND b.subject_id=ANY(CAST(:users AS uuid[])))
                        OR (b.subject_kind='group' AND b.subject_id=ANY(CAST(:groups AS uuid[])))
                        OR (b.subject_kind='device' AND b.subject_id=ANY(CAST(:devices AS uuid[])))
                    )
                ) FROM tenants t WHERE t.id=:tenant_id AND t.is_active
            """), body.model_dump(exclude={"request_id"}))
    except SQLAlchemyError:
        raise HTTPException(503, "Ban status unavailable") from None
    if type(banned) is not bool:
        raise HTTPException(503, "Ban status unavailable")
    return result(tenant_id=str(body.tenant_id), request_id=str(body.request_id), banned=banned)


class HostTenantQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID
    request_id: UUID
    scoped: StrictBool


@router.post("/user/host-tenant")
def host_tenant(body: HostTenantQuery, request: Request):
    engine = database(request, HOST_TENANT)
    tenant = str(body.tenant_id)
    if request.headers.getlist("x-tenant-id") != [tenant]:
        raise HTTPException(403, "Tenant mismatch")
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            db.execute(text("SET LOCAL statement_timeout='2000ms'"))
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
            params = {"id": body.tenant_id}
            active = db.scalar(text("SELECT is_active FROM tenants WHERE id=:id"), params)
            if body.scoped:
                network = db.scalar(text("SELECT network_id FROM authority_tenants WHERE tenant_id=:id"), params)
                active = bool(active and network)
                if active:
                    db.execute(text("SELECT set_config('app.current_network_id', :network, true)"),
                               {"network": network})
                    active = db.scalar(text("SELECT EXISTS (SELECT FROM authority_networks WHERE id=:id AND enabled)"),
                                       {"id": network})
    except SQLAlchemyError:
        raise HTTPException(503, "Host tenant status unavailable") from None
    return result(**body.model_dump(mode="json"), active=active)


class HostSetupQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID
    request_id: UUID
    subject: str = Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


@router.post("/user/host-setup")
def host_setup(body: HostSetupQuery, request: Request):
    """Confirm an existing operator binding. Never create or repair membership."""
    import os
    from hypermesh_service.data_credentials import HOST_SETUP
    from hypermesh_service.credential_guard import check_strength
    from hypermesh_service.startup_lease import ISSUER, MARKETPLACE_TENANT_ID

    engine = database(request, HOST_SETUP)
    check_strength(os.environ.get(HOST_SETUP, ""))
    if (os.getenv("HYPERMESH_DEPLOYMENT_TIER") != "test" or os.getenv("KEYCLOAK_ISSUER") != ISSUER
            or str(body.tenant_id) != "8f8e8d8c-7b6a-4a59-8c3d-2e1f0a9b8c7d"
            or body.tenant_id != MARKETPLACE_TENANT_ID or not body.request_id.int or not UUID(body.subject).int
            or request.headers.getlist("x-tenant-id") != [str(body.tenant_id)]):
        raise HTTPException(403, "TEST marketplace scope required")
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"),
                       {"tenant": str(body.tenant_id)})
            row = db.execute(text("""
                SELECT u.id, h.organization_id
                FROM tenants t JOIN users u ON u.tenant_id=t.id
                JOIN host_organization_bindings h ON h.tenant_id=t.id AND h.keycloak_sub=u.keycloak_sub
                JOIN identity_org_memberships m ON m.tenant_id=t.id AND m.user_id=u.id
                    AND m.organization_id=h.organization_id AND m.active
                WHERE t.id=:tenant AND t.is_active AND u.is_active AND u.deleted_at IS NULL
                  AND u.keycloak_sub=:subject
                  AND EXISTS (
                    SELECT 1 FROM user_group_memberships ug
                    JOIN groups g ON g.tenant_id=t.id AND g.id=ug.group_id
                        AND lower(g.name)='host'
                    WHERE ug.tenant_id=t.id AND ug.user_id=u.id
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM operator_bans b WHERE b.tenant_id=t.id AND b.lifted_at IS NULL AND (
                      (b.subject_kind='user' AND b.subject_id IN (u.id, CAST(:subject_id AS uuid)))
                      OR (b.subject_kind='group' AND b.subject_id IN (
                        SELECT group_id FROM user_group_memberships WHERE tenant_id=t.id AND user_id=u.id
                      ))
                    )
                  )
            """), dict(tenant=body.tenant_id, subject=body.subject, subject_id=UUID(body.subject))).one_or_none()
    except SQLAlchemyError:
        raise HTTPException(503, "Host authority unavailable") from None
    return result(tenant_id=str(body.tenant_id), request_id=str(body.request_id),
                  membership=None if row is None else dict(user_id=str(row.id), organization_id=str(row.organization_id)))


class GroupMembership(Subject):
    tenant_id: UUID
    group_id: UUID


@router.post("/user/group-membership", include_in_schema=False)
def group_membership(body: GroupMembership, request: Request):
    engine = database(request, USER_MEMBERSHIP)
    if not body.subject.strip() or any(ord(c) < 32 or ord(c) == 127 for c in body.subject):
        raise HTTPException(422, "Verified subject required")
    try:
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"),
                       {"tenant": str(body.tenant_id)})
            member = db.scalar(text("""
                SELECT EXISTS (
                    SELECT 1 FROM user_group_memberships m
                    JOIN users u ON u.id = m.user_id AND u.tenant_id = m.tenant_id
                    JOIN groups g ON g.id = m.group_id AND g.tenant_id = m.tenant_id
                    WHERE m.tenant_id = :tenant_id AND m.group_id = :group_id
                      AND u.keycloak_sub = :subject AND u.is_active AND u.deleted_at IS NULL
                )
            """), body.model_dump())
    except SQLAlchemyError:
        raise HTTPException(503, "Membership unavailable") from None
    if type(member) is not bool:
        raise HTTPException(503, "Membership unavailable")
    return result(member=member)


@router.post("/user/tenant-switch-current", include_in_schema=False)
def tenant_switch_current(body: HostSetupQuery, request: Request):
    """Read only current marketplace authority for the authenticated User service."""
    import os
    from hypermesh_service.credential_guard import check_strength
    from hypermesh_service.data_credentials import TENANT_SWITCH
    from hypermesh_service.startup_lease import ISSUER, MARKETPLACE_TENANT_ID

    engine = database(request, TENANT_SWITCH)
    check_strength(os.environ.get(TENANT_SWITCH, ""))
    if (os.getenv("HYPERMESH_DEPLOYMENT_TIER") != "test" or os.getenv("KEYCLOAK_ISSUER") != ISSUER
            or body.tenant_id != MARKETPLACE_TENANT_ID or not body.request_id.int or not UUID(body.subject).int
            or request.headers.getlist("x-tenant-id") != [str(body.tenant_id)]):
        raise HTTPException(403, "TEST marketplace scope required")
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"),
                       {"tenant": str(body.tenant_id)})
            row = db.execute(text("""
                SELECT u.id, u.role_id, r.name, r.permissions,
                    ARRAY(SELECT DISTINCT g.name FROM user_group_memberships m
                          JOIN groups g ON g.id=m.group_id AND g.tenant_id=m.tenant_id
                          WHERE m.tenant_id=t.id AND m.user_id=u.id ORDER BY g.name) AS group_names
                FROM tenants t JOIN users u ON u.tenant_id=t.id
                LEFT JOIN roles r ON r.tenant_id=t.id AND r.id=u.role_id
                WHERE t.id=:tenant AND t.is_active AND u.is_active AND u.deleted_at IS NULL
                  AND u.keycloak_sub=:subject AND (u.role_id IS NULL OR r.id IS NOT NULL)
                  AND EXISTS (SELECT 1 FROM identity_org_memberships m
                              WHERE m.tenant_id=t.id AND m.user_id=u.id AND m.active)
                  AND NOT EXISTS (SELECT 1 FROM account_lifecycles WHERE subject=:subject)
                  AND NOT EXISTS (SELECT 1 FROM identity_retirements WHERE subject=:subject)
                  AND NOT EXISTS (
                    SELECT 1 FROM operator_bans b WHERE b.tenant_id=t.id AND b.lifted_at IS NULL AND (
                      (b.subject_kind='user' AND b.subject_id IN (u.id, CAST(:subject_id AS uuid)))
                      OR (b.subject_kind='group' AND b.subject_id IN (
                        SELECT group_id FROM user_group_memberships WHERE tenant_id=t.id AND user_id=u.id
                      ))
                    )
                  )
            """), dict(tenant=body.tenant_id, subject=body.subject, subject_id=UUID(body.subject))).one_or_none()
    except SQLAlchemyError:
        raise HTTPException(503, "Tenant membership unavailable") from None
    grant = None
    if row is not None:
        assigned = row.role_id is not None
        grant = dict(user_id=str(row.id), role_name=row.name if assigned else "user",
                     permissions=row.permissions if assigned else [], groups=row.group_names if assigned else [])
    return result(tenant_id=str(body.tenant_id), request_id=str(body.request_id), grant=grant)
