"""Verified erasure may remove only a terminal private-model target."""
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.exc import DatabaseError

from hypermesh_service.owner_invariants import PIN_GUARD_SQL


def test_owner_bundle_carries_the_verified_erasure_exception():
    bundle = Path(__file__).resolve().parents[1] / 'src/hypermesh_service/migrations/0002.sql'
    assert PIN_GUARD_SQL.strip().replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION") in bundle.read_text()
    assert "Private lease model pin is immutable" in PIN_GUARD_SQL


def _install(engine):
    with engine.begin() as db:
        db.exec_driver_sql("""
            CREATE TABLE hypermesh_leases (
                id uuid PRIMARY KEY, tenant_id uuid NOT NULL, status text NOT NULL, private_model jsonb);
            CREATE TABLE hypermesh_model_revisions (
                id uuid PRIMARY KEY, tenant_id uuid NOT NULL, owner_sub text NOT NULL, state text NOT NULL,
                retention_hold boolean NOT NULL DEFAULT false, retain_until timestamptz,
                lifecycle_audit jsonb, created_at timestamptz NOT NULL);
            CREATE TABLE hypermesh_model_validations (
                id uuid PRIMARY KEY, tenant_id uuid NOT NULL, revision_id uuid NOT NULL,
                owner_sub text NOT NULL, target_sha256 text NOT NULL);
            CREATE TABLE hypermesh_model_owner_closures (
                tenant_id uuid NOT NULL, owner_sub text NOT NULL, closed_at timestamptz NOT NULL,
                PRIMARY KEY (tenant_id, owner_sub));
        """)
        db.exec_driver_sql(PIN_GUARD_SQL)
        db.exec_driver_sql("""
            CREATE TRIGGER hypermesh_private_lease_pin_immutable
                BEFORE UPDATE ON hypermesh_leases
                FOR EACH ROW EXECUTE FUNCTION hypermesh_private_lease_pin_immutable()
        """)


def _seed(engine, *, status='ended', closed_delta=timedelta(days=90)):
    now = datetime.now(UTC)
    ack = (now - timedelta(days=1)).isoformat()
    tenant, lease, revision, validation = (uuid.uuid4() for _ in range(4))
    pin = {'target': {'revision_id': str(revision)}, 'validation_id': str(validation), 'target_sha256': 'abc'}
    with engine.begin() as db:
        db.execute(text("""
            INSERT INTO hypermesh_model_revisions
                (id, tenant_id, owner_sub, state, lifecycle_audit, created_at)
            VALUES (:id, :tenant, 'owner', 'deleted', CAST(:audit AS jsonb), :created)
        """), {
            'id': revision, 'tenant': tenant, 'created': now - timedelta(days=2),
            'audit': json.dumps([{
                'actor': 'operations', 'action': 'deleted',
                'reason': 'Exact version inventory has no live blobs', 'at': ack,
            }]),
        })
        db.execute(text("""
            INSERT INTO hypermesh_model_validations (id, tenant_id, revision_id, owner_sub, target_sha256)
            VALUES (:id, :tenant, :revision, 'owner', 'abc')
        """), {'id': validation, 'tenant': tenant, 'revision': revision})
        db.execute(text("""
            INSERT INTO hypermesh_model_owner_closures (tenant_id, owner_sub, closed_at)
            VALUES (:tenant, 'owner', :closed)
        """), {'tenant': tenant, 'closed': now - closed_delta})
        db.execute(text("""
            INSERT INTO hypermesh_leases (id, tenant_id, status, private_model)
            VALUES (:id, :tenant, :status, CAST(:pin AS jsonb))
        """), {'id': lease, 'tenant': tenant, 'status': status, 'pin': json.dumps(pin)})
    return tenant, lease


def test_verified_terminal_erasure_may_drop_only_the_target(postgres_sync_url):
    import pytest
    from sqlalchemy.engine import make_url

    schema = 'pin_guard_' + uuid.uuid4().hex
    admin = create_engine(postgres_sync_url)
    with admin.begin() as db:
        db.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    url = make_url(postgres_sync_url).update_query_dict(
        {'options': f'-csearch_path={schema}'}
    ).render_as_string(hide_password=False)
    engine = create_engine(url)
    try:
        _install(engine)
        tenant, lease = _seed(engine)
        with engine.begin() as db:
            db.execute(text("""
                UPDATE hypermesh_leases
                   SET private_model = private_model - 'target'
                 WHERE tenant_id = :tenant AND id = :lease
            """), {'tenant': tenant, 'lease': lease})
            remaining = db.scalar(text('SELECT private_model FROM hypermesh_leases WHERE id = :lease'), {'lease': lease})
        assert 'target' not in remaining
        _tenant, young_lease = _seed(engine, closed_delta=timedelta(days=1))
        with pytest.raises(DatabaseError, match='Private lease model pin is immutable'):
            with engine.begin() as db:
                db.execute(text("""
                    UPDATE hypermesh_leases SET private_model = private_model - 'target'
                     WHERE id = :lease
                """), {'lease': young_lease})
        _tenant, active_lease = _seed(engine, status='active')
        with pytest.raises(DatabaseError, match='Private lease model pin is immutable'):
            with engine.begin() as db:
                db.execute(text("""
                    UPDATE hypermesh_leases SET private_model = private_model - 'target'
                     WHERE id = :lease
                """), {'lease': active_lease})
    finally:
        engine.dispose()
        with admin.begin() as db:
            db.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        admin.dispose()
