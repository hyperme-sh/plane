"""Plane-owned ban transactions. The caller must supply a verified operator subject."""
from uuid import UUID, uuid4, uuid5

from sqlalchemy import text

# User's registration_ban_fixture is restricted to the setup audience.
_SETUP_SUBJECT = str(uuid5(
    UUID("55462e7c-b03c-494c-aaba-e5e0f7b46097"),
    "test-reset-v1:plane-registration-ban:8f8e8d8c-7b6a-4a59-8c3d-2e1f0a9b8c7d:subject",
))


def _scope(db, tenant="", network=""):
    db.execute(text("""
        SELECT set_config('app.current_tenant_id', :tenant, true),
               set_config('app.current_network_id', :network, true)
    """), {"tenant": str(tenant), "network": network})


def authorize_operator(db, tenant, actor):
    if not actor.strip() or actor == _SETUP_SUBJECT:
        raise PermissionError
    _scope(db, tenant)
    network = db.scalar(text("""
        SELECT a.network_id FROM authority_tenants a JOIN tenants t ON t.id=a.tenant_id
        WHERE a.tenant_id=:tenant AND t.is_active FOR SHARE
    """), {"tenant": tenant})
    if not network:
        raise PermissionError
    _scope(db, network=network)
    platform = db.scalar(text("""
        SELECT u.id FROM authority_network_admins a
        JOIN authority_networks n ON n.id=a.network_id
        JOIN users u ON u.id=a.user_id
        WHERE n.id=:network AND n.enabled AND a.enabled AND u.tenant_id IS NULL
          AND u.is_active AND u.deleted_at IS NULL AND u.keycloak_sub=:actor
        FOR SHARE
    """), {"network": network, "actor": actor})
    if not platform:
        raise PermissionError
    _scope(db, tenant)
    if db.scalar(text("""
        SELECT EXISTS (SELECT FROM operator_bans
            WHERE tenant_id=:tenant AND subject_kind='user' AND lifted_at IS NULL
              AND (subject_id=:platform OR subject_id IN
                  (SELECT id FROM users WHERE tenant_id=:tenant AND keycloak_sub=:actor)))
    """), {"tenant": tenant, "actor": actor, "platform": platform}):
        raise PermissionError


def _change(engine, tenant, actor, reason, action, statement, values):
    if not tenant.int or not reason.strip():
        raise ValueError("Tenant and reason required")
    params = dict(values, tenant=tenant, actor=actor, reason=reason.strip())
    with engine.begin() as db:
        db.execute(text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
        authorize_operator(db, tenant, actor)
        row = db.execute(statement, params).mappings().one_or_none()
        if row is None:
            raise LookupError("Active ban not found")
        db.execute(text("""
            INSERT INTO operator_audit
              (id, tenant_id, actor, action, target_kind, target_id, reason, created_at)
            VALUES (:id, :tenant, :actor, :action, :kind, :target, :reason, now())
        """), dict(id=uuid4(), tenant=tenant, actor=actor, action=action,
                   kind=row["subject_kind"], target=str(row["subject_id"]), reason=params["reason"]))
        return dict(row)


def create_ban(engine, tenant, actor, reason, kind, target, label=None):
    if kind not in ("user", "group", "device") or not target.int:
        raise ValueError("Invalid ban subject")
    return _change(engine, tenant, actor, reason, "ban", text("""
        INSERT INTO operator_bans
          (id, tenant_id, subject_kind, subject_id, subject_label, reason, created_by, created_at)
        VALUES (:id, :tenant, :kind, :target, :label, :reason, :actor, now())
        RETURNING *
    """), dict(id=uuid4(), kind=kind, target=target, label=label))


def lift_ban(engine, tenant, actor, reason, ban_id):
    return _change(engine, tenant, actor, reason, "lift_ban", text("""
        UPDATE operator_bans SET lifted_at=now(), lifted_by=:actor, lift_reason=:reason
        WHERE tenant_id=:tenant AND id=:id AND lifted_at IS NULL
        RETURNING *
    """), {"id": ban_id})


def history(db, actor, params):
    db.execute(text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE"))
    authorize_operator(db, params["tenant_id"], actor)
    params.update(params.pop("after") or {"created_at": None, "id": None})
    query = text("""
        SELECT id, tenant_id, subject_kind, subject_id, subject_label, reason,
               created_by, created_at, lifted_at, lifted_by, lift_reason
        FROM operator_bans WHERE tenant_id=:tenant_id
          AND (CAST(:subject_kind AS text) IS NULL OR subject_kind=:subject_kind)
          AND (CAST(:subject_id AS uuid) IS NULL OR subject_id=:subject_id)
          AND (CAST(:created_at AS timestamptz) IS NULL OR (created_at, id) > (:created_at, :id))
        ORDER BY created_at, id LIMIT 101
    """)
    return [dict(row) for row in db.execute(query, params).mappings()]
