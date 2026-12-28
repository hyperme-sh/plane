"""Fixed TEST Host assignment for marketplace reconciliation and interactive repair."""
import os
import sys
from uuid import UUID, uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID
from hypermesh_service.startup_capacity import HOST_SUBJECT, PRIMARY, TENANT
from hypermesh_service.startup_lease import database

EMAIL = "leaser@test.hyperme.sh"
CONFIRM = "assign TEST host-owner to primary"


def _host_group(db, args):
    row = db.execute(text("""
        SELECT g.id, r.permissions FROM groups g
        LEFT JOIN roles r ON r.id=g.role_id AND r.tenant_id=g.tenant_id
        WHERE g.tenant_id=:tenant AND lower(g.name)='host' FOR UPDATE OF g
    """), args).one_or_none()
    if row:
        if row.permissions != []:
            raise ValueError("Unexpected Host authority")
        return row.id

    # A new group needs a tenant-local role. Never reuse an unrelated role.
    return None


def reconcile_owner(engine):
    """Materialize only the TEST leaser. Never create devices or issuer credentials."""
    with engine.connect().execution_options(isolation_level="SERIALIZABLE") as db, db.begin():
        args = dict(tenant=TENANT, scope=str(TENANT), subject=HOST_SUBJECT,
                    person=UUID(HOST_SUBJECT), email=EMAIL)
        db.execute(text("SELECT set_config('app.current_tenant_id', :scope, true)"), args)
        db.execute(text("""
            INSERT INTO users(id,tenant_id,keycloak_sub,email,first_name,last_name,gender,is_active)
            SELECT :person,:tenant,CAST(:subject AS text),CAST(:email AS text),'TEST','Owner','unknown',true
            WHERE NOT EXISTS (
                SELECT 1 FROM users WHERE tenant_id=:tenant
                AND (keycloak_sub=:subject OR lower(email)=:email)
            )
            ON CONFLICT DO NOTHING
        """), args)
        _assign(db, automatic=True)


def _assign(db, *, automatic=False):
    args = dict(tenant=TENANT, scope=str(TENANT), org=PRIMARY, subject=HOST_SUBJECT,
                subject_id=UUID(HOST_SUBJECT), email=EMAIL)
    db.execute(text("SELECT set_config('app.current_tenant_id', :scope, true)"), args)
    if not db.scalar(text("""
        SELECT 1 FROM tenants t JOIN organizations o ON o.tenant_id=t.id
        WHERE t.id=:tenant AND t.name='hyperme.sh TEST' AND t.is_active
          AND o.id=:org AND o.legal_name='Primary TEST organization' FOR UPDATE
    """), args):
        raise ValueError("Missing active marketplace or primary organization")
    user = db.execute(text("""
        SELECT id, keycloak_sub, email, is_active, deleted_at FROM users
        WHERE tenant_id=:tenant AND (keycloak_sub=:subject OR lower(email)=:email)
        FOR UPDATE
    """), args).one_or_none()
    if (not user or user.keycloak_sub != HOST_SUBJECT or user.email != EMAIL
            or not user.is_active or user.deleted_at is not None):
        raise ValueError("Missing active TEST owner")
    group = _host_group(db, args)
    args.update(person=user.id, grp=group or uuid4())
    if db.scalar(text("""
        SELECT EXISTS (SELECT 1 FROM identity_retirements WHERE subject=:subject)
            OR EXISTS (SELECT 1 FROM account_lifecycles WHERE subject=:subject)
            OR EXISTS (
                SELECT 1 FROM operator_bans WHERE tenant_id=:tenant AND lifted_at IS NULL AND (
                  (subject_kind='user' AND subject_id IN (:person,:subject_id))
                  OR (subject_kind='group' AND (subject_id=:grp OR subject_id IN (
                      SELECT group_id FROM user_group_memberships WHERE tenant_id=:tenant AND user_id=:person
                  )))
                )
            )
    """), args):
        raise ValueError("Unavailable TEST owner")
    binding = db.execute(text("""
        SELECT keycloak_sub, organization_id FROM host_organization_bindings
        WHERE tenant_id=:tenant AND (keycloak_sub=:subject OR organization_id=:org) FOR UPDATE
    """), args).one_or_none()
    if binding and tuple(binding) != (HOST_SUBJECT, PRIMARY):
        raise ValueError("Conflicting Host binding")
    member = db.execute(text("""
        SELECT role, active FROM identity_org_memberships
        WHERE tenant_id=:tenant AND organization_id=:org AND user_id=:person FOR UPDATE
    """), args).one_or_none()
    if member and tuple(member) != ("member", True):
        raise ValueError("Conflicting organization membership")

    # An established binding with lost membership needs deliberate operator repair.
    if automatic and binding:
        if not member or not group or not db.scalar(text("""
            SELECT 1 FROM user_group_memberships WHERE tenant_id=:tenant AND group_id=:grp AND user_id=:person
        """), args):
            raise ValueError("Incomplete existing TEST Host membership")
        return

    if group is None:
        args.update(role=uuid4())
        db.execute(text("""
            INSERT INTO roles(id, tenant_id, name, permissions)
            VALUES (:role,:tenant,'test-host-membership','[]')
        """), args)
        db.execute(text("""
            INSERT INTO groups(id, tenant_id, name, role_id) VALUES (:grp,:tenant,'Host',:role)
        """), args)
    if not member:
        db.execute(text("""
            INSERT INTO identity_org_memberships(tenant_id, organization_id, user_id, role, can_purchase, active)
            VALUES (:tenant,:org,:person,'member',false,true)
        """), args)
    if not db.scalar(text("""
        SELECT 1 FROM user_group_memberships WHERE tenant_id=:tenant AND group_id=:grp AND user_id=:person
    """), args):
        db.execute(text("""
            INSERT INTO user_group_memberships(id, tenant_id, user_id, group_id)
            VALUES (:link,:tenant,:person,:grp)
        """), dict(args, link=uuid4()))
    if not binding:
        db.execute(text("""
            INSERT INTO host_organization_bindings(tenant_id, keycloak_sub, organization_id)
            VALUES (:tenant,:subject,:org)
        """), args)


def main():
    try:
        url = database(os.environ)
        if (MARKETPLACE_TENANT_ID != TENANT or len(sys.argv) != 1 or not sys.stdin.isatty()
                or os.getenv("PLANE_TEST_MARKETPLACE_FIXTURE") != f"{TENANT},{PRIMARY}"
                or input(f"Type '{CONFIRM}' to grant Host membership: ") != CONFIRM):
            raise ValueError("Operator confirmation required")
        engine = create_engine(url, isolation_level="SERIALIZABLE", hide_parameters=True)
        try:
            with engine.begin() as db:
                _assign(db)
        finally:
            engine.dispose()
    except (EOFError, OSError, KeyError, ValueError, SQLAlchemyError):
        print("TEST Host assignment refused", file=sys.stderr)
        return 1
    print("TEST Host assignment confirmed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
