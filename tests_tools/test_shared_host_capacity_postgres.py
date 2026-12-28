"""Contract for two independently authenticated contenders in an isolated database."""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError


@pytest.mark.skipif(not os.environ.get('TEST_DATABASE_URL'), reason='isolated PostgreSQL fixture required')
@pytest.mark.parametrize('mixed', [False, True])
def test_exclusive_capacity_and_fenced_replay(mixed):
    engine = create_engine(os.environ['TEST_DATABASE_URL'])
    sql_path = Path(__file__).resolve().parents[1] / 'deployment/shared-host-capacity.sql'
    slot, tenant, test_device, prod_device, test_lease, prod_lease = (uuid4() for _ in range(6))
    contenders = [
        ('fleet_test_fixture', test_device, test_lease),
        ('fleet_prod_fixture', prod_device, prod_lease),
    ]
    barrier = Barrier(2, timeout=10)

    def invoke(contender, operation, wait=False, tenant_id=tenant, *, wrong_kind=False):
        role, device, lease = contender
        if mixed and ((role == 'fleet_test_fixture') != wrong_kind):
            operation += '_certification'
        with engine.begin() as db:
            db.exec_driver_sql(f'SET LOCAL SESSION AUTHORIZATION {role}')
            if wait:
                barrier.wait()
            return db.scalar(text(f'SELECT host_capacity.{operation}(:tenant, :device, :lease)'),
                             {'tenant': tenant_id, 'device': device, 'lease': lease})

    def pending(contender, *, wrong_kind=False):
        role, _, _ = contender
        operation = 'pending'
        if mixed and ((role == 'fleet_test_fixture') != wrong_kind):
            operation += '_certification'
        with engine.begin() as db:
            db.exec_driver_sql(f'SET LOCAL SESSION AUTHORIZATION {role}')
            return db.execute(text(f'SELECT * FROM host_capacity.{operation}(:tenant)'),
                              {'tenant': tenant}).all()

    try:
        with engine.begin() as db:
            db.exec_driver_sql(sql_path.read_text(), execution_options={'no_parameters': True})
            if mixed:
                migration = sql_path.with_name('shared-host-capacity-certification.sql')
                db.exec_driver_sql(migration.read_text(), execution_options={'no_parameters': True})
            db.execute(text('INSERT INTO host_capacity.slot VALUES (:slot)'), {'slot': slot})
            for role, device, _ in contenders:
                db.exec_driver_sql(f'CREATE ROLE {role} NOLOGIN NOSUPERUSER')
                db.exec_driver_sql(f'GRANT USAGE ON SCHEMA host_capacity TO {role}')
                db.exec_driver_sql(f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA host_capacity TO {role}')
                db.execute(text('INSERT INTO host_capacity.participant VALUES (:role, :tenant, :device, :slot)'),
                           {'role': role, 'tenant': tenant, 'device': device, 'slot': slot})
        with ThreadPoolExecutor(max_workers=2) as executor:
            attempts = [executor.submit(invoke, contender, 'reserve', True) for contender in contenders]
            won = [attempt.result(timeout=15) for attempt in attempts]
        assert sum(won) == 1
        winner = contenders[won.index(True)]
        loser = contenders[won.index(False)]
        assert invoke(winner, 'reserve')
        assert invoke(winner, 'owns')
        assert not invoke(loser, 'reserve')
        with pytest.raises(DBAPIError):
            invoke((loser[0], winner[1], winner[2]), 'release')
        with pytest.raises(DBAPIError):
            invoke(winner, 'reserve', tenant_id=uuid4())
        assert pending(winner) == [(winner[1], winner[2])]
        assert pending(loser) == []
        if mixed:
            assert pending(winner, wrong_kind=True) == []
            assert not invoke(winner, 'release', wrong_kind=True)
            assert invoke(winner, 'owns')
        assert invoke(winner, 'release')
        assert pending(winner) == []
        assert not invoke(winner, 'reserve')
        assert invoke(loser, 'reserve')
        assert not invoke(winner, 'release')
        assert invoke(loser, 'owns')
    finally:
        with engine.begin() as db:
            db.exec_driver_sql('DROP SCHEMA IF EXISTS host_capacity CASCADE')
            for role, _, _ in contenders:
                db.exec_driver_sql(f'DROP ROLE IF EXISTS {role}')
        engine.dispose()


def test_shared_inventory_installer():
    from uuid import NAMESPACE_URL, uuid5

    from deployment.capacity_participants import ALIASES, ROLES, bindings

    document = {"slots": {}, "plane_devices": {"test": [], "production": []}}
    tenants = {env: str(uuid4()) for env in ROLES}
    for alias in ALIASES:
        participants = {}
        for env in ROLES:
            item = {"tenant_id": tenants[env], "device_id": str(uuid4())}
            participants[env] = item
            document["plane_devices"][env].append(item.copy())
        document["slots"][alias] = {
            "slot_id": str(uuid5(NAMESPACE_URL, "https://hyperme.sh/fleet/fyberlabs/" + alias)),
            "participants": participants,
        }
    assert len(bindings(document)) == 10
    document["plane_devices"]["test"][0]["device_id"] = str(uuid4())
    with pytest.raises(ValueError):
        bindings(document)


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="isolated PostgreSQL fixture required")
def test_participant_permissions_and_replay():
    import psycopg
    from sqlalchemy.engine import make_url

    from deployment.capacity_participants import ROLES, install

    url = make_url(os.environ["TEST_DATABASE_URL"]).set(drivername="postgresql")
    root = Path(__file__).resolve().parents[1] / "deployment"
    slot = uuid4()
    rows = {(role, uuid4(), uuid4(), slot) for role in ROLES.values()}
    with psycopg.connect(url.render_as_string(hide_password=False), autocommit=True) as conn:
        try:
            for filename in ("shared-host-capacity.sql", "shared-host-capacity-certification.sql"):
                conn.execute((root / filename).read_text())
            for role in ROLES.values():
                conn.execute(psycopg.sql.SQL("CREATE ROLE {} NOLOGIN").format(psycopg.sql.Identifier(role)))
            install(conn, rows)
            install(conn, rows)
            with pytest.raises(ValueError):
                install(conn, {(role, tenant, device, uuid4()) for role, tenant, device, _ in rows})
            for env, role in ROLES.items():
                result = conn.execute("""
                    SELECT has_function_privilege(%s, 'host_capacity.reserve(uuid,uuid,uuid)', 'EXECUTE'),
                           has_function_privilege(%s, 'host_capacity.reserve_certification(uuid,uuid,uuid)', 'EXECUTE'),
                           has_table_privilege(%s, 'host_capacity.reservation', 'UPDATE')
                """, (role, role, role)).fetchone()
                assert result == (True, env == "test", False)
        finally:
            conn.execute("DROP SCHEMA IF EXISTS host_capacity CASCADE")
            for role in ROLES.values():
                conn.execute(psycopg.sql.SQL("DROP ROLE IF EXISTS {}").format(psycopg.sql.Identifier(role)))
