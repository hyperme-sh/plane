"""Additive migration and RLS checks, isolated PostgreSQL in CI only."""
import os
from pathlib import Path
from uuid import uuid4
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, text
from test_peer_inventory import declaration

pytestmark = pytest.mark.skipif(not os.environ.get('TEST_DATABASE_URL'), reason='PostgreSQL CI contract')


@pytest.mark.parametrize('existing', [False, True])
def test_migration_and_rls(existing):
    engine = create_engine(os.environ['TEST_DATABASE_URL'])
    name = 'peer_' + uuid4().hex
    tenant, other = str(uuid4()), str(uuid4())
    ddl = (Path(__file__).resolve().parents[1]/'products/hypermesh/src/hypermesh_service/migrations/0023.sql').read_text()
    try:
        with engine.begin() as db:
            db.exec_driver_sql(f'CREATE SCHEMA {name}')
            db.exec_driver_sql(f'CREATE ROLE {name} NOLOGIN NOSUPERUSER NOBYPASSRLS')
            db.exec_driver_sql(f'SET LOCAL search_path TO {name}')
            if existing:
                db.exec_driver_sql('CREATE TABLE hypermesh_leases (id uuid PRIMARY KEY)')
                db.execute(text('INSERT INTO hypermesh_leases VALUES (:id)'), {'id':uuid4()})
            db.exec_driver_sql(ddl)
            db.exec_driver_sql('ALTER TABLE hypermesh_peers ADD COLUMN last_status_read_at timestamptz')
            db.exec_driver_sql('CREATE TABLE service_outbox(id uuid PRIMARY KEY,tenant_id uuid NOT NULL,envelope jsonb NOT NULL)')
            if existing:
                assert db.scalar(text('SELECT count(*) FROM hypermesh_leases')) == 1
            db.exec_driver_sql(f'GRANT USAGE ON SCHEMA {name} TO {name}')
            db.exec_driver_sql(f'GRANT SELECT,INSERT,UPDATE ON ALL TABLES IN SCHEMA {name} TO {name}')
            db.exec_driver_sql(f'SET LOCAL ROLE {name}')
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"), {'tenant':tenant})
            db.execute(text("INSERT INTO hypermesh_peers(tenant_id,public_key,url,compatibility) VALUES (:tenant,:pin,'https://peer.invalid','{}')"),
                       {'tenant':tenant,'pin':declaration()['peers'][0]['public_key']})
            assert db.scalar(text('SELECT count(*) FROM hypermesh_peers')) == 1
            from hypermesh_service.peer_runtime import emit
            pin = declaration()['peers'][0]['public_key']
            with pytest.raises(RuntimeError):
                with db.begin_nested():
                    db.execute(text("UPDATE hypermesh_peers SET last_refusal='version'"))
                    emit(db,tenant,pin,[],"version",datetime.now(UTC))
                    raise RuntimeError('rollback both')
            assert db.scalar(text('SELECT last_refusal FROM hypermesh_peers')) is None
            assert db.scalar(text('SELECT count(*) FROM service_outbox')) == 0
            emit(db,tenant,pin,['peer.handshake'],"accepted",datetime.now(UTC))
            assert db.scalar(text('SELECT count(*) FROM service_outbox')) == 1
            assert db.scalar(text('SELECT count(*) FROM hypermesh_peer_grants')) == 0
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"), {'tenant':other})
            assert db.scalar(text('SELECT count(*) FROM hypermesh_peers')) == 0
            assert db.execute(text("UPDATE hypermesh_peers SET state='disabled'")).rowcount == 0
    finally:
        with engine.begin() as db:
            db.exec_driver_sql(f'DROP SCHEMA IF EXISTS {name} CASCADE')
            db.exec_driver_sql(f'DROP ROLE IF EXISTS {name}')
        engine.dispose()


def test_pending_lease_requests_serialize_and_stay_tenant_local():
    from concurrent.futures import ThreadPoolExecutor
    from sqlalchemy.engine import make_url
    from sqlalchemy.orm import sessionmaker
    from datetime import timedelta
    from hypermesh_service.peer_inventory import Inventory, lease_requests
    from hypermesh_service.peer_runtime import RuntimePolicy

    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    name = "peer_request_" + uuid4().hex
    migrations = Path(__file__).resolve().parents[1] / "products/hypermesh/src/hypermesh_service/migrations"
    plane = declaration()
    other = declaration()
    tenant, foreign = plane["tenant_id"], other["tenant_id"]
    pin = plane["peers"][0]["public_key"]
    scoped = create_engine(make_url(os.environ["TEST_DATABASE_URL"]).update_query_dict(
        {"options": f"-csearch_path={name} -crole={name}"}
    ))
    try:
        with engine.begin() as db:
            db.exec_driver_sql(f"CREATE SCHEMA {name}")
            db.exec_driver_sql(f"CREATE ROLE {name} NOLOGIN NOSUPERUSER NOBYPASSRLS")
            db.exec_driver_sql(f"SET LOCAL search_path TO {name}")
            db.exec_driver_sql("CREATE TABLE hypermesh_leases (id uuid PRIMARY KEY)")
            for migration in ("0023.sql", "0024.sql", "0034.sql"):
                db.exec_driver_sql((migrations / migration).read_text())
            db.exec_driver_sql(f"GRANT USAGE ON SCHEMA {name} TO {name}")
            db.exec_driver_sql(f"GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA {name} TO {name}")

        owner = Inventory(sessionmaker(scoped))
        for config in (plane, other):
            owner.seed(config)
            owner.grant(config["tenant_id"], pin, "lease.request",
                        datetime.now(UTC) + timedelta(minutes=5), "operator")

        key = str(uuid4())
        terms = {"kind": "p1_hardware", "class_id": "agx-large", "reserved_hours": 1}
        runtime = RuntimePolicy(plane, owner)
        with ThreadPoolExecutor(max_workers=2) as workers:
            first, second = workers.map(lambda _: runtime.request_lease(pin, key, terms), range(2))
        assert first == second
        assert RuntimePolicy(other, owner).request_lease(pin, key, terms) != first
        with owner.transaction(tenant) as (session, _):
            row = session.execute(lease_requests.select()).one()
            assert str(row.request_id) == first["request_id"]
            assert session.scalar(text("SELECT count(*) FROM hypermesh_leases")) == 0
        with owner.transaction(foreign) as (session, _):
            assert session.execute(lease_requests.select()).one().tenant_id == foreign
    finally:
        scoped.dispose()
        with engine.begin() as db:
            db.exec_driver_sql(f"DROP SCHEMA IF EXISTS {name} CASCADE")
            db.exec_driver_sql(f"DROP ROLE IF EXISTS {name}")
        engine.dispose()
