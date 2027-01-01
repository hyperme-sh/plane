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

    from deployment.capacity_participants import ROLES, bindings

    document = {"slots": {}, "plane_devices": {"test": [], "production": []}}
    tenants = {env: str(uuid4()) for env in ROLES}
    for alias in ("one", "two"):
        participants = {}
        for env in ROLES:
            item = {"tenant_id": tenants[env], "device_id": str(uuid4())}
            participants[env] = item
            document["plane_devices"][env].append(item.copy())
        document["slots"][alias] = {
            "slot_id": str(uuid5(NAMESPACE_URL, "https://hyperme.sh/fleet/fyberlabs/" + alias)),
            "participants": participants,
        }
    assert len(bindings(document)) == 4
    first = document["slots"]["one"]
    del first["participants"]["production"]
    document = {"slots": {"one": first}, "plane_devices": {"test": [document["plane_devices"]["test"][0]]}}
    assert len(bindings(document)) == 1
    with pytest.raises(ValueError, match="test"):
        bindings(dict(document, plane_devices={"test": []}))
    with pytest.raises(ValueError, match="device_id"):
        bindings(dict(document, plane_devices={"test": [{"tenant_id": tenants["test"]}]}))
    document["plane_devices"]["test"][0]["device_id"] = str(uuid4())
    with pytest.raises(ValueError):
        bindings(document)


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="isolated PostgreSQL fixture required")
@pytest.mark.parametrize("existing", [0, 1, 2, 3, 4])
def test_participant_permissions_and_replay(existing):
    import psycopg
    from sqlalchemy.engine import make_url

    from deployment.capacity_participants import ROLES, install

    url = make_url(os.environ["TEST_DATABASE_URL"]).set(drivername="postgresql")
    root = Path(__file__).resolve().parents[1] / "deployment"
    slot = uuid4()
    rows = {(role, uuid4(), uuid4(), slot) for role in ROLES.values()}
    with psycopg.connect(url.render_as_string(hide_password=False), autocommit=True) as conn:
        try:
            for role in ROLES.values():
                conn.execute(psycopg.sql.SQL("CREATE ROLE {} NOLOGIN").format(psycopg.sql.Identifier(role)))
            for suffix in ("", "-certification", "-assignments", "-devices")[:existing]:
                conn.execute((root / f"shared-host-capacity{suffix}.sql").read_text())
            if existing == 0:
                conn.execute("DROP ROLE plane_capacity_production")
                with pytest.raises(psycopg.errors.UndefinedObject):
                    install(conn, rows)
                conn.execute("CREATE ROLE plane_capacity_production NOLOGIN")
                assert conn.execute("SELECT to_regnamespace('host_capacity')").fetchone() == (None,)
            install(conn, rows)
            install(conn, rows)
            from runpy import run_path

            check = run_path(str(root.parent / "products/hypermesh/src/hypermesh_service/maintenance_readiness.py"))["MAINTENANCE"]
            with conn.transaction(force_rollback=True):
                def ready():
                    with conn.transaction():
                        conn.execute("SET LOCAL ROLE plane_capacity_test")
                        value = conn.execute(check).fetchone()[0]
                        conn.execute("RESET ROLE")
                        return value

                assert ready() == "ready"
                conn.execute("REVOKE EXECUTE ON FUNCTION host_capacity.maintenance(uuid,uuid,uuid,text) FROM plane_capacity_test")
                assert ready() == "denied"
                install(conn, rows)
                assert ready() == "ready"
                conn.execute("GRANT EXECUTE ON FUNCTION host_capacity.maintenance(uuid,uuid,uuid,text) TO PUBLIC, plane_capacity_production")
                install(conn, rows)
                assert ready() == "ready"
                assert conn.execute("""
                    SELECT has_function_privilege('plane_capacity_production',
                        'host_capacity.maintenance(uuid,uuid,uuid,text)', 'EXECUTE')
                """).fetchone() == (False,)
                conn.execute("ALTER FUNCTION host_capacity.maintenance(uuid,uuid,uuid,text) SECURITY INVOKER")
                assert ready() == "incompatible"
                with pytest.raises(ValueError, match="Incompatible maintenance"):
                    install(conn, rows)
                conn.execute("DROP FUNCTION host_capacity.maintenance(uuid,uuid,uuid,text)")
                assert ready() == "missing"
                conn.execute("CREATE FUNCTION host_capacity.maintenance(text) RETURNS text LANGUAGE sql AS 'SELECT $1'")
                assert ready() == "missing"

            test = next(row for row in rows if row[0] == ROLES["test"])
            prod = next(row for row in rows if row[0] == ROLES["production"])

            def clear(actor, participant):
                with conn.transaction():
                    conn.execute(psycopg.sql.SQL("SET LOCAL SESSION AUTHORIZATION {}").format(
                        psycopg.sql.Identifier(actor[0])))
                    return conn.execute("SELECT host_capacity.maintenance_clear(%s, %s)",
                                        participant[1:3]).fetchone()[0]

            assert clear(test, test)
            assert not clear(test, prod)
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                clear(prod, prod)

            def invoke(actor, function, operation, action=None):
                with conn.transaction():
                    conn.execute(psycopg.sql.SQL("SET LOCAL SESSION AUTHORIZATION {}").format(
                        psycopg.sql.Identifier(actor[0])))
                    params = (*actor[1:3], operation) + ((action,) if action else ())
                    statement = psycopg.sql.SQL("SELECT host_capacity.{}({})").format(
                        psycopg.sql.Identifier(function),
                        psycopg.sql.SQL(",").join([psycopg.sql.Placeholder()] * len(params)))
                    return conn.execute(statement, params).fetchone()[0]

            operation, lease, run = uuid4(), uuid4(), uuid4()
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                invoke(prod, "maintenance", operation, "acquire")
            assert invoke(prod, "reserve", lease)
            assert invoke(test, "maintenance", operation, "acquire") == "occupied"
            assert invoke(prod, "release", lease)
            assert invoke(test, "reserve_certification", run)
            assert invoke(test, "maintenance", operation, "acquire") == "occupied"
            assert invoke(test, "release_certification", run)
            for _ in range(2):
                assert invoke(test, "maintenance", operation, "acquire") == "held"
            assert not clear(test, test)
            assert invoke(test, "maintenance", operation, "busy") == "held"
            assert invoke(test, "maintenance", uuid4(), "busy") == "occupied"
            assert invoke(test, "maintenance", uuid4(), "release") == "unknown"
            assert not invoke(prod, "reserve", uuid4())
            assert not invoke(test, "reserve_certification", uuid4())
            for _ in range(2):
                assert invoke(test, "maintenance", operation, "release") == "released"
            assert clear(test, test)
            assert invoke(test, "maintenance", operation, "acquire") == "released"
            with pytest.raises(ValueError):
                install(conn, {(role, tenant, device, uuid4()) for role, tenant, device, _ in rows})
            active = next(row for row in rows if row[0] == ROLES["test"])
            with pytest.raises(ValueError, match="physical slot"):
                install(conn, {(*active[:3], uuid4())})
            conn.execute("INSERT INTO host_capacity.reservation "
                         "(login_role,tenant_id,device_id,slot_id,lease_id) VALUES (%s,%s,%s,%s,%s)",
                         (*active, uuid4()))
            install(conn, rows)
            extra = (active[0], active[1], uuid4(), uuid4())
            install(conn, rows | {extra})
            replacement = (active[0], active[1], uuid4(), slot)
            with pytest.raises(ValueError, match="active reservation"):
                install(conn, {replacement})
            assert conn.execute("SELECT device_id FROM host_capacity.reservation "
                                "WHERE released_at IS NULL").fetchone() == (active[2],)
            conn.execute("UPDATE host_capacity.reservation SET released_at=now()")
            install(conn, {replacement})
            install(conn, {replacement})
            with pytest.raises(ValueError, match="physical slot"):
                install(conn, {replacement, (*active[:3], uuid4())})
            install(conn, rows)
            install(conn, {replacement})
            assert set(conn.execute("SELECT device_id FROM host_capacity.participant").fetchall()) == {
                (replacement[2],), *((row[2],) for row in rows if row[0] == ROLES["production"])
            }
            for env, role in ROLES.items():
                with conn.transaction():
                    conn.execute(psycopg.sql.SQL("SET LOCAL SESSION AUTHORIZATION {}").format(
                        psycopg.sql.Identifier(role)))
                    visible = conn.execute("SELECT * FROM host_capacity.my_devices()").fetchall()
                    expected = replacement if env == "test" else next(row for row in rows if row[0] == role)
                    assert visible == [(expected[1], expected[2])]
                    assert not conn.execute("SELECT has_table_privilege('host_capacity.participant', 'SELECT')").fetchone()[0]
                for suffix in ("", "_certification"):
                    for operation in ("reserve", "release", "owns", "pending"):
                        args = "uuid" if operation == "pending" else "uuid,uuid,uuid"
                        signature = f"host_capacity.{operation}{suffix}({args})"
                        result = conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')",
                                              (role, signature)).fetchone()
                        assert result == (env == "test" or not suffix,)
                assert conn.execute("SELECT has_table_privilege(%s, 'host_capacity.reservation', 'UPDATE')",
                                    (role,)).fetchone() == (False,)
        finally:
            conn.execute("DROP SCHEMA IF EXISTS host_capacity CASCADE")
            for role in ROLES.values():
                conn.execute(psycopg.sql.SQL("DROP ROLE IF EXISTS {}").format(psycopg.sql.Identifier(role)))

def test_inventory_diagnostics(monkeypatch):
    import io
    from deployment import capacity_participants as installer

    for payload, message in (("", "Invalid inventory JSON"), ("{}", "slots")):
        monkeypatch.setattr(installer.sys, "stdin", io.StringIO(payload))
        with pytest.raises(SystemExit, match=message):
            installer.run()

    def unavailable():
        raise installer.psycopg.OperationalError("private details")

    monkeypatch.setattr(installer, "main", unavailable)
    with pytest.raises(SystemExit, match="OperationalError, SQLSTATE") as failure:
        installer.run()
    assert "private details" not in str(failure.value)


@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="isolated PostgreSQL fixture required")
def test_five_slot_discovery_through_separate_logins():
    """A TEST-only replay preserves the other login's view of the same slots."""
    import secrets

    import psycopg
    from sqlalchemy.engine import make_url

    from deployment.capacity_participants import ROLES, install

    url = make_url(os.environ["TEST_DATABASE_URL"]).set(drivername="postgresql")
    slots = [uuid4() for _ in range(5)]
    tenants = {role: uuid4() for role in ROLES.values()}
    rows = {(role, tenant, uuid4(), slot) for role, tenant in tenants.items() for slot in slots}
    with psycopg.connect(url.render_as_string(hide_password=False), autocommit=True) as admin:
        created = []
        try:
            for role in tenants:
                password = secrets.token_urlsafe(32)
                admin.execute(psycopg.sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    psycopg.sql.Identifier(role), psycopg.sql.Literal(password)))
                created.append(url.set(username=role, password=password))
            install(admin, rows)
            install(admin, {row for row in rows if row[0] == ROLES["test"]})
            for login in created:
                expected = {(tenant, device) for role, tenant, device, _ in rows if role == login.username}
                with psycopg.connect(login.render_as_string(hide_password=False), autocommit=True) as conn:
                    assert conn.execute("SELECT session_user, current_user").fetchone() == (
                        login.username, login.username)
                    visible = conn.execute("SELECT tenant_id, device_id FROM host_capacity.my_devices()").fetchall()
                    assert len(visible) == 5
                    assert set(visible) == expected
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        conn.execute("SELECT 1 FROM host_capacity.participant LIMIT 1")
        finally:
            if len(created) == len(tenants):
                admin.execute("DROP SCHEMA IF EXISTS host_capacity CASCADE")
            for login in created:
                admin.execute(psycopg.sql.SQL("DROP ROLE {}").format(psycopg.sql.Identifier(login.username)))
