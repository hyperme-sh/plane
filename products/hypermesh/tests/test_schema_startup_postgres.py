"""Startup verifies its provisioned schema without inspecting foreign owners."""
import hashlib
import os
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError
from controlplane_events.owner_schema import COMMON_DDL
from hypermesh_service import schema_startup


@pytest.fixture
def owner_schema(postgres_sync_url, monkeypatch, tmp_path):
    schema = 'plane_startup_' + uuid.uuid4().hex
    engine = create_engine(postgres_sync_url)
    with engine.begin() as db:
        db.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    url = make_url(postgres_sync_url).update_query_dict({'options': f'-csearch_path={schema}'}).render_as_string(hide_password=False)
    bundle = tmp_path / '0001.sql'
    bundle.write_text('CREATE TABLE fixture(id integer);')
    monkeypatch.setenv('DATABASE_URL', url)
    monkeypatch.setenv('HYPERMESH_OWNER_SCHEMA_FILE', str(bundle))
    scoped = create_engine(url)
    try:
        yield scoped, bundle
    finally:
        scoped.dispose()
        with engine.begin() as db:
            db.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        engine.dispose()


def provision(engine, bundle, *, digest=None):
    with engine.begin() as db:
        db.exec_driver_sql('CREATE TABLE owner_schema_version(revision text PRIMARY KEY,sha256 text NOT NULL)')
        db.execute(text('INSERT INTO owner_schema_version VALUES (:revision,:digest)'), {
            'revision': '0001_owner_schema',
            'digest': digest or hashlib.sha256((COMMON_DDL + bundle.read_text()).encode()).hexdigest(),
        })


def test_owner_startup_is_idempotent_and_ignores_foreign_revision(owner_schema):
    engine, bundle = owner_schema
    provision(engine, bundle)
    with engine.begin() as db:
        db.exec_driver_sql('CREATE TABLE alembic_version_payment_service(version_num text)')
        db.exec_driver_sql("INSERT INTO alembic_version_payment_service VALUES ('future_foreign_revision')")
    assert schema_startup.main() == schema_startup.main() == 0
    with engine.connect() as db:
        assert db.scalar(text('SELECT version_num FROM alembic_version_payment_service')) == 'future_foreign_revision'


def test_startup_refuses_unprovisioned_owner(owner_schema):
    with pytest.raises(ValueError, match='provision the owner schema'):
        schema_startup.main()


def test_startup_refuses_changed_migration_bytes(owner_schema):
    engine, bundle = owner_schema
    provision(engine, bundle)
    bundle.write_text(bundle.read_text() + '\n-- changed')
    with pytest.raises(ValueError, match='migration identity differs'):
        schema_startup.main()


def test_startup_refuses_wrong_revision(owner_schema):
    engine, bundle = owner_schema
    provision(engine, bundle)
    with engine.begin() as db:
        db.exec_driver_sql("UPDATE owner_schema_version SET revision='unknown_future'")
    with pytest.raises(ValueError, match='migration identity differs'):
        schema_startup.main()


def test_startup_adopts_an_empty_owner_schema_the_guard_accepts(postgres_sync_url, monkeypatch, tmp_path):
    schema = 'plane_adopt_' + uuid.uuid4().hex
    bundle = tmp_path / '0001.sql'
    bundle.write_text('CREATE TABLE fixture(id integer);\n')
    admin = create_engine(postgres_sync_url)
    autocommit = admin.execution_options(isolation_level='AUTOCOMMIT')
    with autocommit.connect() as db:
        try:
            db.exec_driver_sql('CREATE ROLE plane_owner NOLOGIN NOSUPERUSER NOBYPASSRLS')
        except ProgrammingError as exc:
            if 'already exists' not in str(exc):
                raise
    with admin.begin() as db:
        db.exec_driver_sql(f'CREATE SCHEMA "{schema}" AUTHORIZATION plane_owner')
    url = make_url(postgres_sync_url).update_query_dict(
        {'options': f'-csearch_path={schema} -crole=plane_owner'}
    ).render_as_string(hide_password=False)
    monkeypatch.setenv('DATABASE_URL', url)
    monkeypatch.setenv('HYPERMESH_OWNER_SCHEMA_FILE', str(bundle))
    scoped = create_engine(url)
    try:
        assert schema_startup.main() == 0
        from sqlalchemy.orm import sessionmaker
        from hypermesh_service.enrollment_guard import sql_version_present
        assert sql_version_present(sessionmaker(bind=scoped)) is True
    finally:
        scoped.dispose()
        with admin.begin() as db:
            db.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        admin.dispose()


@pytest.mark.parametrize('installed_0026', [False, True])
def test_software_control_owner_schema_has_no_foreign_tenant_dependency(
    postgres_sync_url, monkeypatch, installed_0026,
):
    from hypermesh_service.owner_version import bundle_path

    if owner_bundle := os.environ.get('HYPERMESH_TEST_OWNER_SCHEMA'):
        monkeypatch.setenv('HYPERMESH_OWNER_SCHEMA_FILE', owner_bundle)
    suffix = uuid.uuid4().hex
    name = 'plane_software_' + suffix
    role = 'plane_role_' + suffix
    admin = create_engine(postgres_sync_url)
    scoped = None
    tenant, device, command = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with admin.begin() as db:
        db.exec_driver_sql(f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
        db.exec_driver_sql(f'CREATE SCHEMA "{name}" AUTHORIZATION "{role}"')
    try:
        url = make_url(postgres_sync_url).update_query_dict({
            'options': f'-csearch_path={name} -crole={role}',
        })
        scoped = create_engine(url)
        old = bundle_path().with_name('0026.sql').read_text()
        legacy_hash = hashlib.sha256(old.encode()).hexdigest()
        if installed_0026:
            # This is the historically hosted shape that could see the identity
            # table while applying 0026. Only the test supplies that predecessor.
            def install_legacy(db):
                db.exec_driver_sql(old)
                db.execute(text(
                    "INSERT INTO plane_feature_schema VALUES ('host_software_control', :sha)"
                ), {'sha': legacy_hash})

            with scoped.begin() as db:
                db.exec_driver_sql('CREATE TABLE tenants (id uuid PRIMARY KEY)')
                db.execute(text('INSERT INTO tenants VALUES (:id)'), {'id': tenant})
            with monkeypatch.context() as historical:
                historical.setattr(schema_startup, '_software_control_schema', install_legacy)
                schema_startup.ensure_schema(scoped)
            with scoped.begin() as db:
                db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"),
                           {'tenant': str(tenant)})
                db.execute(text(
                    'INSERT INTO hypermesh_software_commands '
                    '(id, tenant_id, device_id, action, expected_sha256, target_sha256, '
                    'status, created_at, expires_at) VALUES '
                    "(:id, :tenant, :device, 'update', :before, :after, 'pending', now(), now() + interval '1 hour')"
                ), {'id': command, 'tenant': tenant, 'device': device, 'before': 'a'*64, 'after': 'b'*64})

        schema_startup.ensure_schema(scoped)
        outcomes = {uuid.uuid4(): status for status in ("applied", "rejected")}
        with scoped.begin() as db:
            for command_id, status in outcomes.items():
                db.execute(text("""INSERT INTO user_wallet_commands(id, payload_hash, result)
                    VALUES (:id, :digest, jsonb_build_object('status', CAST(:status AS text)))"""),
                    {"id": command_id, "digest": "a" * 64, "status": status})
        schema_startup.ensure_schema(scoped)
        with scoped.begin() as db:
            import sqlalchemy

            rows = db.execute(text("""SELECT id, result FROM user_wallet_commands
                WHERE payload_hash = :digest AND created_at IS NOT NULL"""), {"digest": "a" * 64})
            assert {row.id: row.result["status"] for row in rows} == outcomes

            assert db.scalar(text('select current_schema()')) == name
            assert db.scalar(text(
                'select rolsuper or rolbypassrls from pg_roles where rolname=current_user'
            )) is False
            assert db.scalar(text(
                "SELECT relrowsecurity AND relforcerowsecurity FROM pg_class "
                "WHERE oid='hypermesh_software_commands'::regclass"
            )) is True
            assert sqlalchemy.inspect(db).get_foreign_keys('hypermesh_software_commands', schema=name) == []
            assert db.scalar(text(
                "SELECT sha256 FROM plane_feature_schema WHERE name='host_software_control'"
            )) == legacy_hash
            corrected = bundle_path().with_name('0028.sql').read_bytes()
            assert db.scalar(text(
                "SELECT sha256 FROM plane_feature_schema WHERE name='host_software_control_owner_schema'"
            )) == hashlib.sha256(corrected).hexdigest()
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {'tenant': str(tenant)})
            assert db.scalar(text('SELECT id FROM hypermesh_software_commands')) == (command if installed_0026 else None)
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"),
                       {'tenant': str(uuid.uuid4())})
            assert db.scalar(text('SELECT id FROM hypermesh_software_commands')) is None
    finally:
        if scoped is not None:
            scoped.dispose()
        with admin.begin() as db:
            db.exec_driver_sql(f'DROP SCHEMA "{name}" CASCADE')
            db.exec_driver_sql(f'DROP ROLE "{role}"')
        admin.dispose()


@pytest.mark.parametrize('changed', [False, True])
def test_enrollment_guard_verifies_external_owner_bundle(owner_schema, changed):
    from sqlalchemy.orm import sessionmaker
    from hypermesh_service.enrollment_guard import sql_version_present
    engine, bundle = owner_schema
    provision(engine, bundle)
    if changed:
        bundle.write_text(bundle.read_text() + '\n-- changed')
    assert sql_version_present(sessionmaker(bind=engine)) is (not changed)


@pytest.mark.parametrize("prior_upgrade", [0, 1, 2, 3, 4, 5, 6, 7, 8, 9])
def test_existing_baseline_upgrades_atomically_and_preserves_receipt(owner_schema, monkeypatch, prior_upgrade):
    from hypermesh_service import owner_version
    engine, _ = owner_schema
    import os
    bundle = os.environ.get('HYPERMESH_TEST_OWNER_SCHEMA')
    if bundle:
        monkeypatch.setenv('HYPERMESH_OWNER_SCHEMA_FILE', bundle)
    else:
        monkeypatch.delenv('HYPERMESH_OWNER_SCHEMA_FILE', raising=False)
    baseline = owner_version.bundle_text()
    digest = owner_version.expected_digest(baseline)
    with engine.begin() as db:
        db.exec_driver_sql(COMMON_DDL)
        db.exec_driver_sql(baseline)
        db.execute(text('INSERT INTO owner_schema_version VALUES (:revision,:digest)'),
                   {'revision': owner_version.REVISION, 'digest': digest})
        prior_steps = [owner_version.upgrade_text, owner_version.admission_upgrade_text,
                       owner_version.certification_upgrade_text, owner_version.order_fill_upgrade_text,
                       owner_version.lease_upgrade_text, owner_version.lab_hosts_upgrade_text, owner_version.inactivity_upgrade_text, owner_version.token_attempt_upgrade_text, owner_version.renter_organization_upgrade_text]
        for index, load_sql in enumerate(prior_steps[:prior_upgrade], start=1):
            db.exec_driver_sql(load_sql())
            revision, sha256 = owner_version.expected_versions(digest)[index]
            db.execute(text("INSERT INTO owner_schema_version VALUES (:revision,:sha256)"),
                       {"revision": revision, "sha256": sha256})
        db.execute(text("INSERT INTO hypermesh_jobs(id,tenant_id,device_id,kind,status,created_at) "
                        "VALUES (:id,:tenant,:device,'path_b','passed',now())"),
                   {'id':uuid.UUID(int=700), 'tenant':uuid.UUID(int=701), 'device':uuid.UUID(int=702)})
        db.exec_driver_sql('CREATE TABLE upgrade_sentinel(value text)')
        db.exec_driver_sql("INSERT INTO upgrade_sentinel VALUES ('preserved')")
    assert schema_startup.main() == schema_startup.main() == 0
    with engine.connect() as db:
        versions = db.execute(text('SELECT revision,sha256 FROM owner_schema_version ORDER BY revision')).all()
        assert versions == owner_version.expected_versions(digest)
        assert versions[0] == (owner_version.REVISION, digest)
        assert db.scalar(text('SELECT value FROM upgrade_sentinel')) == 'preserved'
        definition = db.scalar(text("SELECT pg_get_functiondef('hypermesh_private_lease_pin_immutable()'::regprocedure)"))
        assert 'cleanup_ack' in definition
        assert db.scalar(text('SELECT sandbox_result FROM hypermesh_jobs WHERE id=:id'),
                         {'id':uuid.UUID(int=700)}) is None
    with engine.begin() as db:
        db.execute(text("UPDATE hypermesh_jobs SET sandbox_result = CAST(:evidence AS jsonb) WHERE id=:id"),
                   {'id':uuid.UUID(int=700), 'evidence':'{"egress_ok":true}'})
    engine.dispose()
    with engine.connect() as db:
        assert db.scalar(text('SELECT sandbox_result FROM hypermesh_jobs WHERE id=:id'),
                         {'id':uuid.UUID(int=700)}) == {'egress_ok':True}



def test_concurrent_install_rechecks_the_completed_upgrade(owner_schema, monkeypatch):
    from hypermesh_service import owner_version
    engine, _ = owner_schema
    monkeypatch.delenv('HYPERMESH_OWNER_SCHEMA_FILE', raising=False)
    import os
    if os.environ.get('HYPERMESH_TEST_OWNER_SCHEMA'):
        monkeypatch.setenv('HYPERMESH_OWNER_SCHEMA_FILE', os.environ['HYPERMESH_TEST_OWNER_SCHEMA'])
    def concurrent_install(engine, *, revision, ddl):
        # A competing replica wins after this replica observed an empty schema.
        with engine.begin() as db:
            db.exec_driver_sql(COMMON_DDL)
            db.exec_driver_sql(ddl)
            db.execute(text('INSERT INTO owner_schema_version VALUES (:revision,:digest)'),
                       {'revision': revision, 'digest': owner_version.expected_digest(ddl)})
            assert schema_startup._ready(db, owner_version.expected_digest(ddl))
        raise ValueError('Owner migration identity differs')
    monkeypatch.setattr(schema_startup, 'migrate', concurrent_install)
    schema_startup.ensure_schema(engine)
    with engine.connect() as db:
        assert owner_version.version_matches(db.execute(text('SELECT revision,sha256 FROM owner_schema_version')).all(), owner_version.expected_digest())


def test_gateway_key_cleanup_crosses_forced_rls_only_as_table_owner(owner_schema):
    engine, _ = owner_schema
    role = 'ticket_migrator_' + uuid.uuid4().hex
    # Installed-artifact checks relocate SQL separately from the runtime wheel.
    bundle = os.environ.get('HYPERMESH_TEST_OWNER_SCHEMA')
    migration_dir = (Path(bundle).parent if bundle else
                     Path(__file__).resolve().parents[1] / 'src/hypermesh_service/migrations')
    migration = (migration_dir / '0016.sql').read_text()
    first, second, gateway = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with engine.begin() as db:
        db.exec_driver_sql(f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
    try:
        with engine.begin() as db:
            schema = db.scalar(text('SELECT current_schema()'))
            db.exec_driver_sql(f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"')
            db.exec_driver_sql('CREATE TABLE hypermesh_gateways(id uuid, tenant_id uuid)')
            db.exec_driver_sql('CREATE TABLE hypermesh_tunnels(tenant_id uuid, assigned_gateway_id uuid, '
                               'status text, server_public_key text, server_private_key text, peer_private_key text)')
            for tenant, public in ((first,'retained-one'),(second,'retained-two')):
                db.execute(text('INSERT INTO hypermesh_gateways VALUES (:gateway,:tenant)'),{'gateway':gateway,'tenant':tenant})
                db.execute(text("INSERT INTO hypermesh_tunnels VALUES (:tenant,:gateway,'allocated',:public,'old-server','old-peer')"),
                           {'tenant':tenant,'gateway':gateway,'public':public})
            for table in ('hypermesh_gateways','hypermesh_tunnels'):
                db.exec_driver_sql(f'ALTER TABLE {table} OWNER TO "{role}"')
                db.exec_driver_sql(f'ALTER TABLE {table} ENABLE ROW LEVEL SECURITY')
                db.exec_driver_sql(f'ALTER TABLE {table} FORCE ROW LEVEL SECURITY')
                db.exec_driver_sql(f"CREATE POLICY tenant ON {table} USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid)")
            db.exec_driver_sql(f'SET LOCAL ROLE "{role}"')
            assert db.scalar(text('SELECT count(*) FROM hypermesh_tunnels')) == 0
            db.exec_driver_sql(migration)
            assert db.scalar(text('SELECT count(*) FROM hypermesh_tunnels')) == 0
            db.exec_driver_sql('RESET ROLE')
            assert db.scalar(text('SELECT count(*) FROM hypermesh_tunnels WHERE server_private_key IS NOT NULL OR peer_private_key IS NOT NULL')) == 0
            assert set(db.execute(text('SELECT wg_public_key FROM hypermesh_gateways')).scalars()) == {'retained-one','retained-two'}
            assert db.scalar(text("SELECT count(*) FROM pg_class WHERE relnamespace=current_schema()::regnamespace AND relname IN ('hypermesh_gateways','hypermesh_tunnels') AND relrowsecurity AND relforcerowsecurity")) == 2
    finally:
        with engine.begin() as db:
            db.exec_driver_sql(f'DROP OWNED BY "{role}"')
            db.exec_driver_sql(f'DROP ROLE "{role}"')


def test_admission_runtime_tag_upgrade_preserves_authority_hash(owner_schema):
    engine, _ = owner_schema
    bundle = os.environ.get('HYPERMESH_TEST_OWNER_SCHEMA')
    migrations = (Path(bundle).parent if bundle else
                  Path(__file__).resolve().parents[1] / 'src/hypermesh_service/migrations')
    migration = (migrations / '0040.sql').read_text()
    tag = 'registry.test/runtime:test'
    legacy = 'registry.test/runtime@sha256:' + 'a' * 64
    with engine.begin() as db:
        db.exec_driver_sql('CREATE TABLE hypermesh_model_validations(target jsonb, evidence jsonb, target_sha256 text)')
        db.exec_driver_sql('CREATE TABLE hypermesh_leases(private_model jsonb)')
        db.execute(text("""
            INSERT INTO hypermesh_model_validations
            VALUES (jsonb_build_object('runtime_image_digest', CAST(:tag AS text)),
                    jsonb_build_object('runtime_image_digest', CAST(:tag AS text)), 'tag-hash'),
                   (jsonb_build_object('runtime_image_digest', CAST(:legacy AS text)), NULL, 'legacy-hash')
        """), {'tag': tag, 'legacy': legacy})
        db.execute(text("""
            INSERT INTO hypermesh_leases VALUES
            (jsonb_build_object('target', jsonb_build_object('runtime_image_digest', CAST(:tag AS text)),
                                'target_sha256', 'tag-hash'))
        """), {'tag': tag})
        for _ in range(2):
            db.exec_driver_sql(migration)
        rows = db.execute(text('SELECT target, evidence, target_sha256 FROM hypermesh_model_validations ORDER BY target_sha256')).all()
        assert rows == [
            ({'runtime_image_digest': legacy}, None, 'legacy-hash'),
            ({'runtime_image': tag}, {'runtime_image': tag}, 'tag-hash'),
        ]
        assert db.scalar(text('SELECT private_model FROM hypermesh_leases')) == {
            'target': {'runtime_image': tag}, 'target_sha256': 'tag-hash',
        }


def test_runtime_image_ref_upgrade_renames_columns_and_keeps_values(owner_schema):
    engine, _ = owner_schema
    bundle = os.environ.get('HYPERMESH_TEST_OWNER_SCHEMA')
    migrations = (Path(bundle).parent if bundle else
                  Path(__file__).resolve().parents[1] / 'src/hypermesh_service/migrations')
    migration = (migrations / '0041.sql').read_text()
    tag = 'registry.test/runtime:test'
    tables = ('hypermesh_catalog', 'hypermesh_jobs', 'hypermesh_scorecards')
    with engine.begin() as db:
        for table in tables:
            db.exec_driver_sql(f'CREATE TABLE {table}(id int PRIMARY KEY, image_digest VARCHAR(256))')
            db.execute(text(f'INSERT INTO {table} VALUES (1, :tag), (2, NULL)'), {'tag': tag})
        db.exec_driver_sql(migration)
        for table in tables:
            columns = set(db.execute(text(
                'SELECT column_name FROM information_schema.columns '
                'WHERE table_schema = current_schema() AND table_name = :table'
            ), {'table': table}).scalars())
            assert columns == {'id', 'image_ref'}
            assert db.execute(text(f'SELECT id, image_ref FROM {table} ORDER BY id')).all() == [(1, tag), (2, None)]


def test_financial_upgrade_preserves_legacy_lease_and_tenant_scope(owner_schema, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from sqlalchemy.exc import DBAPIError
    from hypermesh_service import owner_version

    engine, _ = owner_schema
    bundle = os.environ.get("HYPERMESH_TEST_OWNER_SCHEMA")
    if bundle:
        monkeypatch.setenv("HYPERMESH_OWNER_SCHEMA_FILE", bundle)
    else:
        monkeypatch.delenv("HYPERMESH_OWNER_SCHEMA_FILE", raising=False)
    baseline = owner_version.bundle_text()
    digest = owner_version.expected_digest(baseline)
    tenant, foreign = uuid.uuid4(), uuid.uuid4()
    original, imported, foreign_lease, renter = (uuid.uuid4() for _ in range(4))
    clock = datetime(2026, 11, 1, tzinfo=UTC)
    retention = clock + timedelta(days=30)
    base_insert = """
        INSERT INTO hypermesh_leases (
            id, tenant_id, kind, status, renter_user_id, class_id, reserved_hours,
            created_at, purpose, token_count, loaded_hours, activated_at, gross_cents
            {extra_columns}
        ) VALUES (
            :id, :tenant, 'p1_hardware', 'ended', :renter, 'agx-large', 1,
            :clock, 'renter', 0, 0, :clock, 1200 {extra_values}
        )
    """

    with engine.begin() as db:
        db.exec_driver_sql(COMMON_DDL)
        db.exec_driver_sql(baseline)
        db.execute(text("INSERT INTO owner_schema_version VALUES (:revision,:digest)"),
                   {"revision": owner_version.REVISION, "digest": digest})
        db.execute(text(base_insert.format(extra_columns="", extra_values="")),
                   {"id": original, "tenant": tenant, "renter": renter, "clock": clock})
    assert schema_startup.main() == 0

    role = "financial_reader_" + uuid.uuid4().hex
    with engine.begin() as db:
        assert db.execute(text("""
            SELECT activated_at, gross_cents, financial_activity_at, financial_retain_until
            FROM hypermesh_leases WHERE id=:id
        """), {"id": original}).one() == (clock, 1200, None, None)
        db.execute(text(base_insert.format(
            extra_columns=", financial_activity_at, financial_retain_until, payout_terms",
            extra_values=", :clock, :retention, CAST(:terms AS jsonb)",
        )), [
            {"id": identifier, "tenant": scope, "renter": renter, "clock": clock,
             "retention": retention, "terms": '{"historical":true}'}
            for identifier, scope in ((imported, tenant), (foreign_lease, foreign))
        ])
        schema = db.scalar(text("SELECT current_schema()"))
        db.exec_driver_sql(f'CREATE ROLE "{role}" NOLOGIN NOBYPASSRLS')
        db.exec_driver_sql(f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"')
        db.exec_driver_sql(f'GRANT SELECT ON hypermesh_leases TO "{role}"')

    try:
        assert schema_startup.main() == 0
        with engine.begin() as db:
            with pytest.raises(DBAPIError, match="Frozen payout terms cannot change"):
                with db.begin_nested():
                    db.execute(text("UPDATE hypermesh_leases SET payout_terms='{}' WHERE id=:id"), {"id": imported})
            db.exec_driver_sql(f'SET LOCAL ROLE "{role}"')
            for scope, expected in ((tenant, {original, imported}), (foreign, {foreign_lease})):
                db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"),
                           {"tenant": str(scope)})
                rows = db.execute(text("""
                    SELECT id, financial_activity_at, financial_retain_until, payout_terms
                    FROM hypermesh_leases
                """)).all()
                assert {row.id for row in rows} == expected
                for row in rows:
                    if row.id != original:
                        assert row[1:] == (clock, retention, {"historical": True})
    finally:
        with engine.begin() as db:
            db.exec_driver_sql(f'DROP OWNED BY "{role}"')
            db.exec_driver_sql(f'DROP ROLE "{role}"')


def test_retired_checkout_column_cleanup_preserves_leases(owner_schema):
    from hypermesh_service.models import HypermeshLease

    engine, _ = owner_schema
    bundle = os.environ.get("HYPERMESH_TEST_OWNER_SCHEMA")
    migrations = (Path(bundle).parent if bundle else
                  Path(__file__).resolve().parents[1] / "src/hypermesh_service/migrations")
    migration = (migrations / "0043.sql").read_text()
    assert "checkout_session_id" not in HypermeshLease.__table__.columns
    with engine.begin() as db:
        db.exec_driver_sql(
            "CREATE TABLE hypermesh_leases(id int PRIMARY KEY, checkout_session_id varchar(255))"
        )
        db.exec_driver_sql("INSERT INTO hypermesh_leases VALUES (1, 'retired')")
        for _ in range(2):
            db.exec_driver_sql(migration)
        assert list(db.execute(text("SELECT * FROM hypermesh_leases")).keys()) == ["id"]
        assert db.scalar(text("SELECT id FROM hypermesh_leases")) == 1


@pytest.mark.parametrize("installed_0044", [False, True])
def test_startup_upgrades_existing_owner_schema_for_host_drain(
    owner_schema, monkeypatch, installed_0044,
):
    from datetime import UTC, datetime

    from sqlalchemy import select
    from hypermesh_service.models import HypermeshDevice
    from hypermesh_service.owner_version import bundle_path

    engine, _ = owner_schema
    if bundle := os.environ.get("HYPERMESH_TEST_OWNER_SCHEMA"):
        monkeypatch.setenv("HYPERMESH_OWNER_SCHEMA_FILE", bundle)
    else:
        monkeypatch.delenv("HYPERMESH_OWNER_SCHEMA_FILE")

    with monkeypatch.context() as previous:
        previous.setattr(schema_startup, "_owner_host_drain_schema", lambda connection: None)
        assert schema_startup.main() == 0

    device, tenant, owner = (uuid.uuid4() for _ in range(3))
    requested_at = datetime(2026, 11, 1, tzinfo=UTC)
    marker = HypermeshDevice.owner_close_requested_at
    pending_close = select(marker).where(HypermeshDevice.id == device)
    with engine.begin() as db:
        db.execute(text("""
            INSERT INTO hypermesh_devices (
                id, tenant_id, host_org_id, class_id, serial, path_a, path_b_state,
                loaded_instance_state, enrolled, created_at, sell_state, role
            ) VALUES (
                :device, :tenant, :owner, 'agx-large', 'existing-host', '{}', 'pending',
                'none', true, :created, 'off', 'renter'
            )
        """), {"device": device, "tenant": tenant, "owner": owner, "created": requested_at})
        if installed_0044:
            db.exec_driver_sql(bundle_path().with_name("0044.sql").read_text())
            db.execute(text(
                "UPDATE hypermesh_devices SET owner_close_requested_at=:clock WHERE id=:device"
            ), {"clock": requested_at, "device": device})
        else:
            with pytest.raises(ProgrammingError, match="owner_close_requested_at"):
                with db.begin_nested():
                    db.execute(pending_close)

    assert schema_startup.main() == schema_startup.main() == 0
    with engine.connect() as db:
        assert db.execute(pending_close).scalar_one() == (requested_at if installed_0044 else None)
        assert db.scalar(text("SELECT to_regclass('ix_hm_devices_pending_owner_close')"))
        assert db.scalar(text(
            "SELECT sha256 FROM plane_feature_schema WHERE name='owner_host_drain'"
        )) == hashlib.sha256(bundle_path().with_name("0046.sql").read_bytes()).hexdigest()


def test_peer_owner_uses_plane_tables_and_monotonic_observations(owner_schema):
    from hypermesh_service.gateway_peer_owner import _READ, _REPORT

    engine, _ = owner_schema
    scope = {"tenant": uuid.uuid4(), "tunnel": uuid.uuid4(), "gateway": uuid.uuid4()}
    directory = Path(schema_startup.__file__).parent / "migrations"
    with engine.begin() as db:
        db.exec_driver_sql("""CREATE TABLE hypermesh_tunnels (
            id uuid PRIMARY KEY, tenant_id uuid, assigned_gateway_id uuid, status text, peer_public_key text)""")
        db.exec_driver_sql((directory / "0050.sql").read_text())
        db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": str(scope["tenant"])})
        db.execute(text("INSERT INTO hypermesh_tunnels VALUES (:tunnel, :tenant, :gateway, 'allocated', 'key')"), scope)
        for replica, epoch in (("replica-a", 100), ("replica-b", 110), ("replica-a", 100)):
            db.execute(_REPORT, scope | {"replica": replica, "epoch": epoch, "peer": "key"})
        assert db.execute(_READ, scope | {"cutoff": 109}).mappings().one()["replica"] == "replica-b"
        assert db.execute(_READ, scope | {"cutoff": 110}).first() is None
        assert db.execute(_READ, scope | {"gateway": uuid.uuid4(), "cutoff": 99}).first() is None
        db.execute(text("UPDATE hypermesh_tunnels SET status='revoked' WHERE id=:tunnel"), scope)
        assert db.execute(_READ, scope | {"cutoff": 99}).first() is None


@pytest.mark.parametrize("group", [False, True])
def test_storage_recovery_postgres(owner_schema, monkeypatch, group):
    from concurrent.futures import ThreadPoolExecutor
    from test_storage_recovery import ROOT, client_for, scope
    from hypermesh_service import storage_recovery as api

    engine, _ = owner_schema
    domain = scope(group)
    monkeypatch.setattr(api, "time", lambda: 100)
    directory = Path(__file__).resolve().parents[1] / "src/hypermesh_service/migrations"
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE tenants(id uuid PRIMARY KEY, is_active boolean NOT NULL)")
        db.execute(text("INSERT INTO tenants VALUES (:tenant,true)"), {"tenant": domain["tenant"]})
        for name in ("0058.sql", "0062.sql"):
            db.exec_driver_sql((directory / name).read_text())
    with client_for(monkeypatch, domain, engine) as client:
        def post(action, body, status=200):
            response = client.post(ROOT + action, json=body)
            assert response.status_code == status, response.text
            return response.json()

        def allocate(item):
            return dict(item, allocation=str(uuid.uuid4()), policyDigest="1"*64, bindingDigest="2"*64,
                        issuedAt=98, expiresAt=200, predicate="named-circle" if group else None)

        first = domain
        second = dict(first, object=scope(group)["object"])
        ref = dict(kind="wrap" if group else "ciphertext", digest="3"*64, length=64, location="4"*64)
        for item in (first, second):
            initial = post("allocate", allocate(item))
            assert post("allocate", allocate(item)) == initial
            post("allocate", dict(allocate(item), bindingDigest="a"*64), 409)
            snapshot = post("reference", item | ref)
            assert post("reference", item | ref) == snapshot
            assert post("observe", dict(item, location=ref["location"])) == snapshot
            post("reference", dict(item | ref, length=65), 409)
            post("observe", dict(item, location="5"*64), 409)

        commands = [dict(item, command=c*64, location=ref["location"]) for item,c in [(first,"6"), (second,"7")]]
        with ThreadPoolExecutor(2) as workers:
            states = list(workers.map(lambda body: post("retire", body), commands))
        if group:
            for state in states:
                assert state["references"] == [dict(kind="wrap", digest=ref["digest"], length=64)]
        else:
            assert sorted(len(s["references"]) for s in states) == [0, 1]
        for command, state in zip(commands, states, strict=True):
            assert post("retire", command)["references"] == state["references"]
            post("retire", dict(command, command="8"*64), 409)
            finished = post("finish", command)
            assert finished["phase"] == 2 and finished["references"] == []
            assert post("finish", command) == finished
            post("reference", dict(first, object=command["object"]) | ref, 409)
        third = dict(first, object=scope(group)["object"])
        post("allocate", allocate(third))
        if group:
            # A new set owns a different key even at the same provider.
            assert post("reference", third | ref)["references"] == states[0]["references"]
            post("allocate", allocate(first), 409)
        else:
            post("reference", third | ref, 409)
            post("reference", dict(third | ref, digest="9"*64, length=api.MAX_BYTES))
            fourth = dict(first, object=scope(group)["object"])
            post("allocate", allocate(fourth))
            post("reference", dict(fourth | ref, digest="a"*64), 403)

        reservation = dict(tenant=domain["tenant"], owner=domain["owner"], slot="b"*64, length=128)
        assert post("reserve", reservation) == reservation
        assert post("reserve", reservation) == reservation
        post("reserve", dict(reservation, tenant=str(uuid.uuid4())), 403)
        post("reserve", dict(reservation, length=api.MAX_BYTES-1))
        post("reserve", reservation)
        def reserve_last(char):
            return client.post(ROOT + "reserve", json=dict(reservation, slot=char*64, length=1)).status_code
        with ThreadPoolExecutor(2) as workers:
            assert sorted(workers.map(reserve_last, "cd")) == [200, 403]


def test_budget_uuid_attribution_postgres(owner_schema):
    """Exercise the tenant lookup and insert against the disposable CI schema."""
    from types import SimpleNamespace
    from fastapi import HTTPException
    from hypermesh_service import payment_budgets as budgets
    from unittest.mock import patch

    engine, _ = owner_schema
    tenant, other, candidate = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with engine.begin() as db:
        db.exec_driver_sql("""
            CREATE TABLE users (tenant_id uuid NOT NULL, id uuid PRIMARY KEY, keycloak_sub text);
            CREATE TABLE crypto_agent_budgets (
                id uuid PRIMARY KEY, tenant_id uuid NOT NULL, user_id uuid, label text,
                owner_pubkey text NOT NULL, mint_pubkey text NOT NULL,
                ceiling_lamports bigint NOT NULL, allocated_lamports bigint NOT NULL
            );
        """)
        db.execute(text("INSERT INTO users VALUES (:tenant,:id,'actor')"),
                   {"tenant": tenant, "id": candidate})

    body = budgets.Create(owner_pubkey="1"*32, mint_pubkey="1"*32,
                          ceiling_lamports=12, user_id=candidate)
    request = SimpleNamespace()
    with patch.object(budgets, "database", return_value=engine):
        assert budgets.create(tenant, body, request).status_code == 200
        assert budgets.create(other, body, request).status_code == 200
        with engine.begin() as db:
            db.execute(text("INSERT INTO users VALUES (:tenant,:id,:subject)"),
                       {"tenant": tenant, "id": uuid.uuid4(), "subject": str(candidate)})
        with pytest.raises(HTTPException) as failure:
            budgets.create(tenant, body, request)
        assert failure.value.status_code == 409
    with engine.begin() as db:
        links = db.execute(text("SELECT tenant_id,user_id FROM crypto_agent_budgets")).all()
        assert len(links) == 2
        assert dict(links) == {tenant: candidate, other: None}


@pytest.fixture
def credential_domain(owner_schema, monkeypatch, request):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from hypermesh_service import credential_source as api

    engine, _ = owner_schema
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    monkeypatch.setattr(api, "time", lambda: 101)
    tenant = str(uuid.uuid4())
    source = str(uuid.uuid4())
    monkeypatch.setenv(api.SOURCE_ACCESS_ENV, "verifier")
    monkeypatch.setenv("PLANE_ACL_CREDENTIAL_TENANT_ID", tenant)
    monkeypatch.setenv("PLANE_ACL_CREDENTIAL_SOURCE_ID", source)
    root = Path(__file__).resolve().parents[1]
    directory = root / "owner-schema" if (root / "owner-schema").exists() else root / "src/hypermesh_service/migrations"
    rotation, revoke = b'{"kind":"rotate","seq":1}', b'{"kind":"revoke"}'
    accounts = {"alice": (b"founder", [rotation, revoke], 0), "bob": (b"genesis", [], None)}
    if hasattr(request, "param"):
        accounts = {request.param: (b"initial", [], None)}
    checkpoint = api.authority_digest(accounts)
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE tenants (id uuid PRIMARY KEY, is_active boolean NOT NULL)")
        db.exec_driver_sql((directory / "0059.sql").read_text())
        db.exec_driver_sql((directory / "0067.sql").read_text())
        db.execute(text("INSERT INTO tenants VALUES(:tenant,true)"), {"tenant": tenant})
        for domain in (source, str(uuid.uuid4())):
            scope = {"tenant": tenant, "source": domain}
            db.execute(text("""SELECT set_config('app.current_tenant_id',:tenant,true),
                               set_config('app.acl_source_id',:source,true)"""), scope)
            db.execute(text("INSERT INTO acl_sources VALUES(:tenant,:source,1)"), scope)
            db.execute(text("INSERT INTO acl_freshness_sources VALUES(:tenant,:source,1)"), scope)
            db.execute(text("INSERT INTO acl_authority_checkpoint VALUES(:tenant,:source,:digest)"),
                       scope | {"digest": checkpoint})
            for principal, (genesis, entries, floor) in accounts.items():
                params = scope | {"principal": principal}
                db.execute(text("INSERT INTO acl_history_accounts VALUES(:tenant,:source,:principal,:genesis)"),
                           params | {"genesis": genesis})
                if floor is not None:
                    db.execute(text("INSERT INTO acl_history_head_floors VALUES(:tenant,:source,:principal,:floor)"),
                               params | {"floor": floor})
                for i, row in enumerate(entries, 1):
                    db.execute(text("INSERT INTO acl_history_entries VALUES(:tenant,:source,:principal,:i,:row)"),
                               params | {"i": i, "row": row})

    return app, tenant, source, rotation, revoke, checkpoint


def test_credential_domain_postgres(credential_domain):
    """Verify the 0059 scope predicates, conditional head updates and clock fence."""
    from base64 import b64decode
    from fastapi.testclient import TestClient

    app, tenant, source, rotation, revoke, checkpoint = credential_domain
    engine = app.state.hm_persist.engine
    with TestClient(app, base_url="https://plane.example/hypermesh/internal/acl/credential-source/") as client:
        client.headers["Authorization"] = "Bearer verifier"
        body = dict(tenant=tenant, source=source, evaluatedAt=101)
        before = client.post("read", json=body)
        assert before.status_code == 200 and before.headers["cache-control"] == "no-store"
        assert before.json()["authorityDigest"] == checkpoint.hex()
        alice, bob = before.json()["accounts"]
        assert alice["principal"] == "alice" and bob["principal"] == "bob"
        assert [b64decode(entry) for entry in alice["entries"]] == [rotation, revoke]
        assert bob["headFloor"] is None
        observation = dict(body, authorityDigest=checkpoint.hex(), heads={"alice": 1, "bob": 0})
        reply = client.post("observe", json=observation)
        assert reply.status_code == 200
        assert client.post("observe", json=observation).status_code == 409
        after = client.post("read", json=body).json()
        assert after["authorityDigest"] == reply.json()["authorityDigest"] != checkpoint.hex()
        assert [row["headFloor"] for row in after["accounts"]] == [1, 0]
        observation.update(authorityDigest=after["authorityDigest"], heads={"alice": 0, "bob": 0})
        assert client.post("observe", json=observation).status_code == 409
        with engine.begin() as db:
            scope = {"tenant": tenant, "source": source}
            db.execute(text("""SELECT set_config('app.current_tenant_id',:tenant,true),
                               set_config('app.acl_source_id',:source,true)"""), scope)
            db.execute(text("""DELETE FROM acl_history_entries
                               WHERE tenant_id=:tenant AND source_id=:source AND revision=2"""), scope)
        assert client.post("read", json=body).status_code == 409


@pytest.fixture
def journals(credential_domain, monkeypatch):
    from fastapi.testclient import TestClient
    from hypermesh_service import acl_journals
    from hypermesh_service.private_data import JOURNAL_ACCESS_ENV

    app, tenant, source, *_ = credential_domain
    app.include_router(acl_journals.router)
    monkeypatch.setenv(JOURNAL_ACCESS_ENV, "journals")
    with TestClient(app, base_url="https://plane.example/hypermesh/internal/acl/") as client:
        client.headers["Authorization"] = "Bearer journals"
        yield client, dict(tenant=tenant, source=source, evaluatedAt=101), app.state.hm_persist.engine


def journal_commit(selector, snapshot, document=None, **values):
    from base64 import b64encode
    from hypermesh_service.acl_journal_store import encoded

    body = dict(selector, authorityDigest=snapshot["authorityDigest"],
                expectedRevision=snapshot["revision"], expectedCheckpoint=snapshot["checkpoint"])
    if "floors" in snapshot:
        body["expectedFloors"] = snapshot["floors"]
    if "catalogDigest" in snapshot:
        body.update(expectedCatalog=snapshot["catalogDigest"], expectedAllocation=snapshot["allocation"])
    if document is not None:
        body["document"] = b64encode(document if isinstance(document, bytes) else encoded(document)).decode()
    return body | values


def test_contact_journal_postgres(journals):
    client, domain, _ = journals
    selector = dict(domain, principal="a" * 64 + "." + "b" * 64, kind="vault")
    for field in ("tenant", "source"):
        assert client.post("contacts/read", json=selector | {field: str(uuid.uuid4())}).status_code == 403
    assert client.post("contacts/read", json=selector, headers={"Authorization": "Bearer verifier"}).status_code == 403
    before = client.post("contacts/read", json=selector).json()
    assert before["checkpoint"] is None and before["revision"] == 0
    update = journal_commit(selector, before, b"a" * 28)
    assert client.post("contacts/commit", json=update).json()["revision"] == 1
    assert client.post("contacts/commit", json=update).status_code == 409
    current = client.post("contacts/read", json=selector).json()
    assert current["document"] == update["document"]
    assert client.post("contacts/commit", json=journal_commit(selector, current, b"b" * 28)).status_code == 200
    assert client.post("contacts/read", json=selector | {"kind": "descriptor"}).json()["document"] is None


def test_forum_journal_postgres(journals):
    from hypermesh_service.acl_journal_store import encoded

    client, domain, engine = journals
    selector = dict(domain, scope="forum")
    held = {"forum": "forum-a", "rotationMode": "owner-chain", "policy": {}, "policyUntil": 150,
            "rows": [], "delegationRows": [{"kind": "revocation", "record": {"delegationId": "d"}}]}
    nonce = bytes(32)
    inner = hashlib.sha256(b"0" + nonce + encoded(held)).digest()
    digest = hashlib.sha256(encoded([domain["tenant"], "forum"]) + inner).digest()
    with engine.begin() as db:
        db.execute(text("""SELECT set_config('app.current_tenant_id',:tenant,true),
                           set_config('app.acl_source_id',:source,true)"""), domain)
        db.execute(text("INSERT INTO acl_statement_scopes VALUES(:tenant,:source,'forum',0,:nonce,:doc)"),
                   domain | {"nonce": nonce, "doc": encoded(held)})
        db.execute(text("INSERT INTO acl_statement_checkpoints VALUES(:tenant,:source,'forum',:digest)"),
                   domain | {"digest": digest})
        db.execute(text("INSERT INTO acl_forum_owner_chain_floor_scopes VALUES(:tenant,:source,'forum',32)"), domain)
        db.execute(text("INSERT INTO acl_freshness_forum_owner_chain_floor_scopes VALUES(:tenant,:source,'forum',32)"), domain)
    before = client.post("statements/read", json=selector).json()
    assert before["checkpoint"] == digest.hex()
    assert client.post("statements/read", json=selector | {"scope": "other"}).status_code == 409
    floor = dict(minSeq=0, headSeq=1, headId="1" * 64)
    rollback = journal_commit(selector, before, held | {"delegationRows": []}, floors={"alice": floor})
    assert client.post("statements/commit", json=rollback).status_code == 409
    assert client.post("statements/read", json=selector).json()["floors"] == {}
    row = {"kind": "object", "record": {"owner": "alice", "object": "stmt_1"}}
    event = dict(deliveryId="delivery", sequence=1, principal="alice", statementId="stmt_1",
                 tenant=domain["tenant"], forumId="forum-a")
    updated = held | {"rows": [row], "forumUpdates": {"delivery:1": event}}
    change = journal_commit(selector, before, updated, floors={"alice": floor})
    assert client.post("statements/commit", json=change).status_code == 200
    assert client.post("statements/commit", json=change).status_code == 409
    after = client.post("statements/read", json=selector).json()
    assert after["nonce"] == before["nonce"] and after["document"] == change["document"]
    assert after["floors"] == {"alice": floor}
    fork = journal_commit(selector, after, floors={"alice": floor | {"headId": "2" * 64}})
    assert client.post("statements/commit", json=fork).status_code == 409


def test_media_journal_access_postgres(journals):
    client, domain, _ = journals
    operations = {"media/catalog": domain}
    for kind, selector in [
        ("media", dict(domain, object="media_a")),
        ("groups", dict(domain, predicate="same-group", setId="set_a")),
    ]:
        snapshot = client.post(f"{kind}/read", json=selector)
        assert snapshot.status_code == 200
        operations[f"{kind}/read"] = selector
        operations[f"{kind}/commit"] = journal_commit(selector, snapshot.json())

    for route, body in operations.items():
        for key in ("tenant", "source"):
            denied = client.post(route, json=body | {key: str(uuid.uuid4())})
            assert denied.status_code == 403, (route, key)
        denied = client.post(route, json=body, headers={"Authorization": "Bearer verifier"})
        assert denied.status_code == 403, route
        assert client.post(route, json=body | {"evaluatedAt": 100}).status_code == 409, route


def test_media_journal_postgres(journals):
    from hypermesh_service.acl_journal_store import encoded

    client, domain, _ = journals
    item = dict(domain, object="media_a")
    other = dict(domain, object="media_b")
    group = dict(domain, predicate="same-group", setId="set_a")
    base = dict(policy={}, policyUntil=150)
    grant = dict(id=str(uuid.uuid4()), digest="1" * 64)
    before = client.post("media/read", json=item).json()
    create = journal_commit(item, before, base, allocation=grant)
    assert client.post("media/commit", json=create).status_code == 200
    assert client.post("media/commit", json=create).status_code == 409
    conflict = journal_commit(other, client.post("media/read", json=other).json(), base, allocation=grant)
    assert client.post("media/commit", json=conflict).status_code == 409
    assert client.post("media/catalog", json=domain).json()["objects"] == ["media_a"]
    fresh = client.post("groups/read", json=group).json()
    assert client.post("groups/commit", json=journal_commit(group, fresh, base)).status_code == 200
    bound = dict(claims=dict(tenant=domain["tenant"], source=domain["source"], predicate="same-group", set="set_a"),
                 allocation=str(uuid.uuid4()))
    allocation = dict(id=bound["allocation"], digest=hashlib.sha256(encoded(bound)).hexdigest())
    current = client.post("groups/read", json=group).json()
    cohort = dict(base, allocation=bound, rows=[{"stated": 1}])
    bind = journal_commit(group, current, cohort, allocation=allocation)
    assert client.post("groups/commit", json=bind).status_code == 200
    wrong = dict(group, predicate="named-circle")
    alias = journal_commit(wrong, client.post("groups/read", json=wrong).json(), cohort, allocation=allocation)
    assert client.post("groups/commit", json=alias).status_code == 409
    view = client.post("media/read", json=item).json()
    confirm = journal_commit(item, view)
    assert client.post("media/commit", json=confirm).status_code == 200
    consent = client.post("groups/read", json=group).json()
    cohort["rows"].append({"stated": 0})
    withdraw = journal_commit(group, consent, cohort)
    assert client.post("groups/commit", json=withdraw).status_code == 200
    assert client.post("media/commit", json=confirm).status_code == 409
    current = client.post("media/read", json=item).json()
    deleted = dict(policy={}, policyUntil=0, deletion=dict(owner="a", command="delete", proofDigest="x", claims={}))
    assert client.post("media/commit", json=journal_commit(item, current, deleted)).status_code == 200
    tombstone = client.post("media/read", json=item).json()
    deleted["deletion"]["cleanupComplete"] = True
    assert client.post("media/commit", json=journal_commit(item, tombstone, deleted)).status_code == 200
    assert client.post("media/catalog", json=domain).json()["objects"] == []
    assert client.post("media/read", json=item).json()["active"] is False


def test_sea_enrollment_is_tenant_bound_single_use_and_non_replacing(owner_schema, monkeypatch):
    from types import SimpleNamespace
    from fastapi import HTTPException
    from hypermesh_service.sea_enrollment import Account, Proof, challenge, complete

    engine, _ = owner_schema
    tenant = uuid.uuid4()
    monkeypatch.setenv("SEA_ENROLLMENT_TENANT_ID", str(tenant))
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE tenants(id uuid PRIMARY KEY)")
        db.execute(text("INSERT INTO tenants VALUES (:id)"), {"id": tenant})
        db.exec_driver_sql((Path(schema_startup.__file__).parent / "migrations/0063.sql").read_text())
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(hm_persist=SimpleNamespace(engine=engine))))
    account = Account(tenant=tenant, account="a" * 64)
    key = "x" * 64 + "." + "y" * 64
    first = challenge(request, account)
    assert first["principal"] is None
    proof = Proof(**account.model_dump(), challenge=first["challenge"], principal=key)
    assert complete(request, proof) == {"principal": key}
    with pytest.raises(HTTPException) as replay:
        complete(request, proof)
    assert replay.value.status_code == 409
    second = challenge(request, account)
    assert second["principal"] == key
    with pytest.raises(HTTPException) as replacement:
        complete(request, proof.model_copy(update={"challenge": second["challenge"], "principal": key[::-1]}))
    assert replacement.value.status_code == 409
    with pytest.raises(HTTPException) as foreign:
        challenge(request, account.model_copy(update={"tenant": uuid.uuid4()}))
    assert foreign.value.status_code == 403


@pytest.mark.parametrize("destination", ["farcaster", "atproto", "nostr"])
def test_social_grants_postgres(owner_schema, monkeypatch, destination):
    from current_schema import migration_sql
    from time import time
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import social_grants as social

    engine, _ = owner_schema
    tenant = str(uuid.uuid4())
    monkeypatch.setenv("PLANE_SOCIAL_TENANT_ID", tenant)
    monkeypatch.setenv(social.SOCIAL, "connector-only")
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE tenants(id uuid PRIMARY KEY, is_active boolean)")
        db.execute(text("INSERT INTO tenants VALUES (:id,true)"), {"id": tenant})
        db.exec_driver_sql(migration_sql("0066.sql"))
    app = FastAPI()
    app.include_router(social.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    grant = dict(tenant=tenant, grant=str(uuid.uuid4()), account=str(uuid.uuid4()),
                 destination=destination, principal="a"*64 + "." + "b"*64)
    consent = dict(grant, expires=int(time()) + 600)
    with TestClient(app, base_url="https://plane.example/hypermesh/internal/social-grants/") as client:
        client.headers["Authorization"] = "Bearer connector-only"
        assert client.post("check", json=grant).json() == {"allowed": False}
        for expiry in (1, int(time()) + 32*86400):
            assert client.post("consent", json=dict(grant, expires=expiry)).status_code == 409
        for _ in range(2):
            assert client.post("consent", json=consent).json() == {"grant": grant["grant"]}
        other = "nostr" if destination != "nostr" else "atproto"
        for change in ({"destination": other}, {"account": str(uuid.uuid4())},
                       {"principal": "c"*64 + "." + "d"*64}):
            assert client.post("check", json=grant | change).json() == {"allowed": False}
            assert client.post("revoke", json=grant | change).status_code == 404
            assert client.post("consent", json=consent | change).status_code == 409
        assert client.post("check", json=grant).json() == {"allowed": True}
        for _ in range(2):
            assert client.post("revoke", json=grant).status_code == 200
        assert client.post("consent", json=consent).status_code == 409
        assert client.post("check", json=grant).json() == {"allowed": False}


def test_network_authority_scopes_and_platform_admins(owner_schema):
    from sqlalchemy.exc import IntegrityError

    engine, _ = owner_schema
    tenant, platform, member = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    role = "authority_" + uuid.uuid4().hex
    # Roll back the test role along with its grants.
    with engine.connect() as db:
        schema = db.scalar(text("SELECT current_schema()"))
        db.exec_driver_sql("CREATE TABLE tenants(id uuid PRIMARY KEY)")
        db.exec_driver_sql("CREATE TABLE users(id uuid PRIMARY KEY, tenant_id uuid)")
        db.execute(text("INSERT INTO tenants VALUES (:id)"), {"id": tenant})
        db.execute(text("INSERT INTO users VALUES (:platform,NULL), (:member,:tenant)"),
                   {"platform": platform, "member": member, "tenant": tenant})
        db.exec_driver_sql((Path(schema_startup.__file__).parent / "migrations/0064.sql").read_text())
        db.exec_driver_sql(f'CREATE ROLE "{role}" NOLOGIN NOBYPASSRLS')
        db.exec_driver_sql(f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"')
        db.exec_driver_sql(f'GRANT SELECT ON users TO "{role}"')
        db.exec_driver_sql(f'GRANT SELECT, INSERT ON authority_networks, authority_network_admins, '
                           f'authority_tenants TO "{role}"')
        db.exec_driver_sql(f'SET LOCAL ROLE "{role}"')
        db.exec_driver_sql("SET LOCAL app.current_network_id = 'one'")
        db.exec_driver_sql("INSERT INTO authority_networks VALUES ('one', true)")
        grant = text("INSERT INTO authority_network_admins VALUES ('one', :id, true)")
        with pytest.raises(IntegrityError, match="platform identity"), db.begin_nested():
            db.execute(grant, {"id": member})
        db.execute(grant, {"id": platform})
        db.execute(text("SELECT set_config('app.current_tenant_id', :id, true)"), {"id": str(tenant)})
        db.execute(text("INSERT INTO authority_tenants VALUES (:id, 'one')"), {"id": tenant})
        assert db.scalar(text("SELECT user_id FROM authority_network_admins")) == platform
        db.exec_driver_sql("SET LOCAL app.current_network_id = 'two'")
        assert db.scalar(text("SELECT network_id FROM authority_tenants")) == "one"
        assert db.scalar(text("SELECT count(*) FROM authority_networks")) == 0
        assert db.scalar(text("SELECT count(*) FROM authority_network_admins")) == 0
        with pytest.raises(ProgrammingError, match="row-level security"), db.begin_nested():
            db.execute(grant, {"id": platform})
        db.exec_driver_sql("SET LOCAL app.current_tenant_id = ''")
        assert db.scalar(text("SELECT count(*) FROM authority_tenants")) == 0


def test_sea_test_fixture_survives_restart_without_reactivating(owner_schema, monkeypatch):
    engine, _ = owner_schema
    tenant = "afee9b29-1706-5590-bbbf-e58df8945ac0"
    monkeypatch.setenv("PLANE_TEST_S3RCH_TENANT_NAME", "s3r.ch TEST")
    monkeypatch.setenv("SEA_ENROLLMENT_TENANT_ID", tenant)
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE tenants(id uuid PRIMARY KEY, name text UNIQUE, is_active boolean)")
    for _ in range(2):
        schema_startup.ensure_s3rch_test_tenant(engine)
    with engine.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM tenants WHERE is_active")) == 1
        db.execute(text("UPDATE tenants SET is_active=false WHERE id=:id"), {"id": tenant})
    with pytest.raises(ValueError, match="inactive"):
        schema_startup.ensure_s3rch_test_tenant(engine)


def test_operator_bans_require_live_authority_and_atomic_audit(owner_schema):
    from sqlalchemy.exc import IntegrityError
    from hypermesh_service.operator_bans import create_ban, lift_ban

    engine, _ = owner_schema
    tenant, other, platform, member, target = [uuid.uuid4() for _ in range(5)]
    role = "operator_" + uuid.uuid4().hex
    with engine.begin() as db:
        schema = db.scalar(text("SELECT current_schema()"))
        for name in ("0053.sql", "0064.sql"):
            db.exec_driver_sql((Path(schema_startup.__file__).parent / "migrations" / name).read_text())
        db.execute(text("INSERT INTO tenants(id,name,is_active) VALUES (:id,:name,true)"),
                   [{"id": tenant, "name": "first"}, {"id": other, "name": "second"}])
        db.execute(text("""
            INSERT INTO users(id,tenant_id,keycloak_sub,first_name,last_name,email,gender,is_active)
            VALUES (:id,:tenant,'admin','A','B',:email,'unknown',true)
        """), [{"id": platform, "tenant": None, "email": "admin@example.org"},
               {"id": member, "tenant": tenant, "email": "member@example.org"}])
        db.exec_driver_sql("INSERT INTO authority_networks VALUES ('one',true),('two',true)")
        db.execute(text("INSERT INTO authority_tenants VALUES (:id,:network)"),
                   [{"id": tenant, "network": "one"}, {"id": other, "network": "two"}])
        db.execute(text("INSERT INTO authority_network_admins VALUES ('one',:id,true)"), {"id": platform})
        db.exec_driver_sql(f'CREATE ROLE "{role}" NOLOGIN NOBYPASSRLS')
        db.exec_driver_sql(f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"')
        db.exec_driver_sql(f'GRANT SELECT, UPDATE ON tenants, users, authority_tenants, '
                           f'authority_networks, authority_network_admins TO "{role}"')
        db.exec_driver_sql(f'GRANT SELECT, INSERT, UPDATE ON operator_bans TO "{role}"')
        db.exec_driver_sql(f'GRANT INSERT ON operator_audit TO "{role}"')
    runtime = create_engine(engine.url.update_query_dict({"options": f"-csearch_path={schema} -crole={role}"}))
    try:
        def ban(scope=tenant):
            return create_ban(runtime, scope, "admin", "reason", "device", target)

        with pytest.raises(PermissionError):
            ban(other)
        row = ban()
        with pytest.raises(IntegrityError):
            ban()
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE authority_network_admins SET enabled=false")
        with pytest.raises(PermissionError):
            lift_ban(runtime, tenant, "admin", "retry", row["id"])
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE authority_network_admins SET enabled=true")
            db.exec_driver_sql("ALTER TABLE operator_audit ADD CHECK (reason <> 'reject')")
        with pytest.raises(IntegrityError):
            lift_ban(runtime, tenant, "admin", "reject", row["id"])
        assert lift_ban(runtime, tenant, "admin", "ok", row["id"])["lifted_by"] == "admin"
        with pytest.raises(LookupError):
            lift_ban(runtime, tenant, "admin", "again", row["id"])
        with engine.begin() as db:
            assert sorted(db.scalars(text("SELECT action FROM operator_audit"))) == ["ban", "lift_ban"]
        for identity in (platform, member):
            create_ban(runtime, tenant, "admin", "blocked", "user", identity)
            with pytest.raises(PermissionError):
                ban()
            with engine.begin() as db:
                db.exec_driver_sql("UPDATE operator_bans SET lifted_at=now() WHERE lifted_at IS NULL")
    finally:
        runtime.dispose()
        with engine.begin() as db:
            db.exec_driver_sql(f'DROP OWNED BY "{role}"')
            db.exec_driver_sql(f'DROP ROLE "{role}"')


_INITIAL_OWNER = "A" * 64 + "." + "A" * 64


@pytest.mark.parametrize("credential_domain", [_INITIAL_OWNER], indirect=True)
def test_initialize_squad_postgres(journals, credential_domain):
    from concurrent.futures import ThreadPoolExecutor
    from base64 import b64decode
    from hypermesh_service.acl_journal_store import parse
    from hypermesh_service.acl_journals import Rotation

    client, domain, _ = journals
    rotation = Rotation(v=1, kind="owner-rotate", principal=_INITIAL_OWNER, seq=1, prevKey=_INITIAL_OWNER,
                        nextKey="B" * 64 + "." + "B" * 64, prevId="0" * 64, issuedAt=99,
                        prevSig="p" * 128, nextSig="n" * 128)
    ownership = dict(object="forum_p_" + "0" * 192 + "_" + "a" * 32,
                     owner=_INITIAL_OWNER, issuedAt=100, sig="s" * 128)
    selector = dict(domain, scope="fresh_squad")
    body = dict(selector, authorityDigest=credential_domain[-1].hex(), rotation=rotation.model_dump(),
                ownership=ownership, policy={}, policyUntil=120,
                floor=dict(minSeq=1, headSeq=1, headId=rotation.head_id()))
    route = "statements/initialize"
    for key in ("tenant", "source"):
        assert client.post(route, json=body | {key: str(uuid.uuid4())}).status_code == 403
    assert client.post(route, json=body, headers={"Authorization": "Bearer verifier"}).status_code in (401, 403)
    for change in (dict(evaluatedAt=100), dict(authorityDigest="0"*64), dict(policyUntil=101),
                   dict(floor=body["floor"] | {"headId": "a"*64})):
        assert client.post(route, json=body | change).status_code == 409
    assert client.post("statements/read", json=selector).status_code == 409

    competing = body | {"ownership": ownership | {"object": ownership["object"][:-1] + "b"}}
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(lambda candidate: client.post(route, json=candidate), (body, competing)))
    assert sorted(r.status_code for r in replies) == [200, 409]
    index = next(i for i, r in enumerate(replies) if r.status_code == 200)
    winner = (body, competing)[index]
    receipt = replies[index].json()
    assert client.post(route, json=winner).json() == receipt
    assert client.post(route, json=(competing, body)[index]).status_code == 409
    held = client.post("statements/read", json=selector).json()
    assert held["revision"] == 0 and held["checkpoint"] == receipt["checkpoint"]
    assert held["floors"] == {_INITIAL_OWNER: body["floor"]}
    doc = parse(b64decode(held["document"]))
    assert doc["forum"] == receipt["forum"] == winner["ownership"]["object"]
    assert [r["record"] for r in doc["rows"]] == [body["rotation"], winner["ownership"]]


@pytest.mark.parametrize("disable", ["UPDATE stream_policies SET enabled=false", "UPDATE tenants SET is_active=false"])
def test_stream_reservations_postgres(disable, owner_schema, monkeypatch):
    from current_schema import migration_sql
    from test_stream_reservations import ROOT, client_for

    engine, _ = owner_schema
    tenant = str(uuid.uuid4())
    policy = dict(tenant_id=tenant, generation=str(uuid.uuid4()))
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE tenants(id uuid PRIMARY KEY, is_active boolean)")
        db.execute(text("INSERT INTO tenants VALUES (:id,true)"), {"id": tenant})
        db.exec_driver_sql(migration_sql("0058.sql"))
        db.exec_driver_sql(migration_sql("0068.sql"))
        db.execute(text("INSERT INTO stream_policies (tenant_id,daily_bytes,generation,enabled) VALUES (:tenant_id,32000000000,:generation,true)"), policy)
        now = db.scalar(text("SELECT floor(extract(epoch FROM clock_timestamp()))::bigint"))
    with client_for(monkeypatch, tenant, engine) as client:
        def post(operation, body, status=200):
            response = client.post(ROOT + operation, json=body)
            assert response.status_code == status, response.text
            if status == 200:
                assert response.headers["cache-control"] == "no-store"
                assert "token_hash" not in response.text
            return response.json()

        binding = post("acquire", policy)
        post("acquire", policy, 409)
        post("outstanding", policy, 422)
        post("outstanding", dict(policy, controller_id=str(uuid.uuid4())), 409)
        assert binding["generation"] == policy["generation"] and binding["tenant_id"] == tenant
        policy = binding
        publish = dict(policy, action="publish", room="alpha", principal="host", source_ip="192.0.2.1",
                       token_hash="a"*64, reservation_id=str(uuid.uuid4()), expires_at=now+120)
        read = dict(publish, action="read", token_hash="b"*64, principal="reader",
                    reservation_id=str(uuid.uuid4()), expires_at=now+300)
        with engine.connect() as db:
            acquired_until = db.scalar(text("SELECT controller_until FROM stream_policies"))
        post("reserve", read, 409)
        row = post("reserve", publish)
        with engine.connect() as db:
            assert db.scalar(text("SELECT controller_until FROM stream_policies")) == acquired_until
        assert post("outstanding", policy)["sessions"] == [row]
        with engine.connect() as db:
            assert db.scalar(text("SELECT controller_until FROM stream_policies")) > acquired_until
        assert row["reserved_bytes"] == (row["expires_at"] - row["issued_at"]) * 391000
        lookup = dict(policy, path=row["path"], token_hash=publish["token_hash"])
        assert post("lookup", lookup) == row
        consume = dict(lookup, reservation_id=row["reservation_id"], media_session=str(uuid.uuid4()))
        assert post("consume", consume)["phase"] == 1
        post("consume", consume, 409)
        post("lookup", lookup, 409)
        close = dict(tenant_id=tenant, controller_id=policy["controller_id"], reservation_id=row["reservation_id"], pending_only=True)
        post("close", close)
        reader = post("reserve", read)
        assert reader["expires_at"] == row["expires_at"] and reader["path"] == row["path"]
        post("close", dict(close, pending_only=False))
        post("consume", dict(consume, reservation_id=read["reservation_id"], token_hash=read["token_hash"],
                             media_session=str(uuid.uuid4())), 409)
        new_policy = dict(policy, generation=str(uuid.uuid4()))
        with engine.begin() as db:
            db.execute(text("UPDATE stream_policies SET generation=:generation"), new_policy)
        post("outstanding", policy, 403)
        assert post("outstanding", new_policy)["sessions"] == [reader]
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE stream_policies SET controller_until=clock_timestamp()-interval '1 second'")
        post("outstanding", new_policy, 409)
        replacement = post("acquire", dict(tenant_id=tenant, generation=new_policy["generation"]))
        assert replacement["controller_id"] != policy["controller_id"]
        post("outstanding", new_policy, 409)
        cleanup = dict(close, reservation_id=reader["reservation_id"])
        post("close", cleanup, 409)
        post("reserve", dict(publish, generation=new_policy["generation"], room="beta",
                             reservation_id=str(uuid.uuid4()), token_hash="c"*64), 409)
        new_policy = replacement
        assert post("outstanding", new_policy)["sessions"] == [reader]
        target = dict(tenant_id=tenant)
        post("acquire-cleanup", target, 403)
        with engine.begin() as db:
            db.exec_driver_sql(disable)
        post("acquire-cleanup", target, 409)
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE stream_policies SET controller_until=clock_timestamp()-interval '1 second'")
        recovery = post("acquire-cleanup", target)
        assert recovery["sessions"] == [reader]
        post("close", dict(cleanup, controller_id=new_policy["controller_id"]), 409)
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE tenants SET is_active=true")
            db.exec_driver_sql("UPDATE stream_policies SET enabled=true")
        post("outstanding", dict(new_policy, controller_id=recovery["controller_id"]), 409)
        post("close", dict(cleanup, controller_id=recovery["controller_id"]))
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE stream_policies SET controller_until=clock_timestamp()-interval '1 second'")
        new_policy = post("acquire", dict(target, generation=new_policy["generation"]))
        assert post("outstanding", new_policy)["sessions"] == []
        with engine.begin() as db:
            assert db.scalar(text("SELECT sum(reserved_bytes) FROM stream_sessions")) == (
                reader["reserved_bytes"] + row["reserved_bytes"])


def test_conversation_messages_postgres(owner_schema, monkeypatch):
    from current_schema import migration_sql
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import conversation_messages as convo

    engine, _ = owner_schema
    tenant = str(uuid.uuid4())
    monkeypatch.setenv("PLANE_CONVERSATION_MESSAGES_TENANT_ID", tenant)
    monkeypatch.setenv(convo.CONVERSATION_MESSAGES, "conversation-service")
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE tenants(id uuid PRIMARY KEY, is_active boolean)")
        db.execute(text("INSERT INTO tenants VALUES (:id,true)"), {"id": tenant})
        db.exec_driver_sql(migration_sql("0082.sql"))
    app = FastAPI()
    app.include_router(convo.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    dotted = "f" * 64 + "." + "e" * 64
    principal_a = dotted
    principal_b = "a" * 64 + "." + "b" * 64
    person_author = dict(
        person=dict(principal=dotted),
        assurance="bound",
        origin=dict(kind="sea", network="s3r.ch"),
    )
    scope = dict(tenant=tenant, conversation_id="squad-forum")
    mention_targets = [
        dict(principal=principal_b),
        dict(owner_principal=principal_a, bot_name="ally"),
    ]
    append = dict(
        scope,
        author=person_author,
        text="first",
        mentions=mention_targets,
        client_message_id="cm-1",
        idempotency_principal=principal_a,
    )
    fallback_author = dict(
        bot_pair=dict(owner_principal=dotted, bot_name="helper"),
        assurance="owner-fallback",
        origin=dict(kind="sea", network="s3r.ch"),
    )
    with TestClient(app, base_url="https://plane.example/hypermesh/internal/conversation-messages/") as client:
        client.headers["Authorization"] = "Bearer conversation-service"
        empty_forum = "empty-squad-forum"
        client.post("register", json=dict(tenant=tenant, conversation_id=empty_forum))
        first = client.post("append", json=append).json()
        assert first["replay"] is False
        assert first["message"]["cursor"]
        replay = client.post("append", json=append).json()
        assert replay["replay"] is True
        assert replay["message"]["message_id"] == first["message"]["message_id"]
        conflict = append | {"text": "changed"}
        assert client.post("append", json=conflict).status_code == 409
        bot_conflict = append | {"author": fallback_author}
        assert client.post("append", json=bot_conflict).status_code == 409
        name_conflict = append | {
            "author": dict(
                fallback_author,
                bot_pair=dict(owner_principal=dotted, bot_name="other-bot"),
            )
        }
        assert client.post("append", json=name_conflict).status_code == 409
        assert client.post("append", json=append).json()["replay"] is True
        unknown_cursor = convo.encode_cursor(99)
        assert (
            client.post("read", json=dict(scope, after_cursor=unknown_cursor)).status_code == 422
        )
        other_caller = append | {"idempotency_principal": principal_b}
        assert client.post("append", json=other_caller).json()["replay"] is False
        fallback = client.post(
            "append",
            json=dict(scope, author=fallback_author, text="via-bot", mentions=[]),
        ).json()["message"]
        assert fallback["author"]["assurance"] == "owner-fallback"
        second = client.post(
            "append",
            json=dict(scope, author=person_author, text="second", mentions=[]),
        ).json()["message"]
        page = client.post("read", json=dict(scope, limit=1)).json()
        assert len(page["messages"]) == 1
        assert page["messages"][0]["message_id"] == first["message"]["message_id"]
        assert page["next_cursor"] == first["message"]["cursor"]
        tail = client.post("read", json=dict(scope, after_cursor=page["next_cursor"], limit=50)).json()
        tail_ids = [row["message_id"] for row in tail["messages"]]
        assert second["message_id"] in tail_ids
        listed = client.post(
            "list",
            json=dict(tenant=tenant, conversation_ids=["missing", "squad-forum", empty_forum]),
        ).json()
        assert listed["conversations"] == [empty_forum, "squad-forum"]


def test_room_inbox_postgres(owner_schema, monkeypatch):
    from current_schema import migration_sql
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import room_webhooks as rooms

    engine, _ = owner_schema
    tenant = str(uuid.uuid4())
    monkeypatch.setenv("PLANE_ROOM_EVENTS_TENANT_ID", tenant)
    monkeypatch.setenv(rooms.ROOM_EVENTS, "room-service")
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE tenants(id uuid PRIMARY KEY, is_active boolean)")
        db.execute(text("INSERT INTO tenants VALUES (:id,true)"), {"id": tenant})
        db.exec_driver_sql(migration_sql("0065.sql"))
    app = FastAPI()
    app.include_router(rooms.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    owner = "a" * 64 + "." + "b" * 64
    recipient = "c" * 64 + "." + "d" * 64
    scope = dict(tenant=tenant, owner=owner, room="room")
    create = scope | {"recipient": recipient}
    with TestClient(app, base_url="https://plane.example/hypermesh/internal/room-webhooks/") as client:
        client.headers["Authorization"] = "Bearer room-service"
        sub = client.post("subscribe", json=create).json()["subscription"]
        assert client.post("subscribe", json=create).json()["subscription"] == sub
        assert client.post("list", json=scope).json()["subscriptions"] == [
            dict(subscription=sub, recipient=recipient)]
        inbox = dict(tenant=tenant, subscription=sub, room="room", recipient=recipient)
        event = dict(type="room.message.created", author=owner, message="m", text="hello", createdAt=1)
        delivery = dict(inbox, eventId="event", event=event)
        for _ in range(2):
            assert client.post("receive", json=delivery).status_code == 200
        changed = delivery | {"event": event | {"text": "other"}}
        assert client.post("receive", json=changed).status_code == 409
        for invalid in ({"room": "other"}, {"recipient": owner}):
            assert client.post("inbox", json=inbox | invalid).status_code == 404
            assert client.post("receive", json=delivery | invalid).status_code == 404
        remove = dict(scope, subscription=sub)
        client.post("remove", json=remove | {"owner": recipient})
        row, = client.post("inbox", json=inbox).json()["events"]
        assert row["event"] == event
        assert client.post("inbox", json=dict(inbox, after=row["position"])).json()["events"] == []
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"), {"tenant": tenant})
            db.execute(text("UPDATE room_inbox SET received_at=now()-interval '25 hours'"))
        assert client.post("inbox", json=inbox).json()["events"] == []
        assert client.post("receive", json=delivery).status_code == 200
        assert client.post("remove", json=remove).status_code == 200
        assert client.post("inbox", json=inbox).status_code == 404
        assert client.post("receive", json=delivery).status_code == 404


@pytest.mark.parametrize("credential_domain", [_INITIAL_OWNER], indirect=True)
def test_vault_publication_postgres(journals, credential_domain):
    from concurrent.futures import ThreadPoolExecutor

    client, domain, _ = journals
    selector = dict(domain, authorityDigest=credential_domain[-1].hex(), principal=_INITIAL_OWNER,
                    vaultId="a"*64, objectId=None)
    write = dict(selector, digest="b"*64, expectedRevision=None, expiresAt=120)
    route = "vault/commit"
    for key in ("tenant", "source"):
        assert client.post(route, json=write | {key: str(uuid.uuid4())}).status_code == 403
    for change in (dict(authorityDigest="0"*64), dict(principal="B"*64 + "." + "B"*64), dict(expiresAt=101)):
        assert client.post(route, json=write | change).status_code == 409
    assert client.post("vault/read", json=selector).json()["revision"] is None
    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(lambda body: client.post(route, json=body), (write, write | dict(digest="c"*64))))
    assert sorted(r.status_code for r in replies) == [200, 409]
    winner = next(r.json() for r in replies if r.status_code == 200)
    assert "accounts" not in winner
    assert client.post("vault/read", json=selector).json() == winner
    assert client.post(route, json=write).status_code == 409


@pytest.mark.parametrize("credential_domain", [_INITIAL_OWNER], indirect=True)
def test_revocation_before_pointer_lock_rejects_inflight_upload(journals, credential_domain, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from hypermesh_service import credential_source as authority

    client, domain, engine = journals
    selector = dict(domain, authorityDigest=credential_domain[-1].hex(), principal=_INITIAL_OWNER,
                    vaultId="d"*64, objectId="e"*64)
    write = dict(selector, digest=selector["objectId"], expectedRevision=None, expiresAt=120)
    lock = authority.locked_checkpoint
    waiting, resume = Event(), Event()

    def pause(db, scope):
        waiting.set()
        assert resume.wait(10)
        return lock(db, scope)

    monkeypatch.setattr(authority, "locked_checkpoint", pause)
    revoked = credential_domain[-2]
    digest = authority.authority_digest({_INITIAL_OWNER: (b"initial", [revoked], None)})
    with ThreadPoolExecutor(1) as pool:
        response = pool.submit(client.post, "vault/commit", json=write)
        try:
            assert waiting.wait(10)
            with engine.begin() as db:
                lock(db, domain)
                db.execute(text("""INSERT INTO acl_history_entries VALUES
                    (:tenant,:source,:principal,1,:entry)"""), domain | dict(principal=_INITIAL_OWNER, entry=revoked))
                db.execute(text("""UPDATE acl_authority_checkpoint SET digest=:digest
                    WHERE tenant_id=:tenant AND source_id=:source"""), domain | dict(digest=digest))
        finally:
            resume.set()
        assert response.result().status_code == 409
    after = client.post("vault/read", json=selector | dict(authorityDigest=digest.hex()))
    assert after.json()["digest"] is None


@pytest.fixture
def sea_journals(journals):
    """Expose the enrollment and journal APIs together for isolated CI."""
    from hypermesh_service import sea_enrollment

    client, _, engine = journals
    client.app.include_router(sea_enrollment.router)
    root = Path(__file__).resolve().parents[1]
    with engine.begin() as db:
        db.exec_driver_sql((root / "src/hypermesh_service/migrations/0063.sql").read_text())
    return journals


def test_marketplace_replay_and_scope(owner_schema):
    from controlplane_events.outbox import OUTBOX_DDL
    from current_schema import migration_sql
    from hypermesh_service import marketplace

    engine, _ = owner_schema
    tenant = uuid.uuid4()
    with engine.begin() as db:
        db.exec_driver_sql(COMMON_DDL)
        db.exec_driver_sql(OUTBOX_DDL)
        db.exec_driver_sql(migration_sql("0069.sql"))
    command = marketplace.CreateListing(
        operation_id=uuid.uuid4(), seller_id=uuid.uuid4(),
        listing={"title": "item", "listing_type": "config", "price_type": "free"},
    )
    first = marketplace.create(tenant, command, engine)
    assert marketplace.create(tenant, command, engine) == first
    with marketplace.transaction(engine, tenant) as db:
        assert db.scalar(text("SELECT count(*) FROM service_outbox")) == 1
        assert db.scalar(text("SELECT count(*) FROM plane_marketplace_listings")) == 1
    with marketplace.transaction(engine, uuid.uuid4()) as db:
        assert db.scalar(text("SELECT relforcerowsecurity AND relrowsecurity FROM pg_class "
                              "WHERE oid='plane_marketplace_listings'::regclass"))
        if not db.scalar(text("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user")):
            assert db.scalar(text("SELECT count(*) FROM plane_marketplace_listings")) == 0


def test_acl_policy_operations(owner_schema, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from current_schema import migration_sql
    from hypermesh_service import acl_policies as api

    engine, _ = owner_schema
    tenant, other = str(uuid.uuid4()), str(uuid.uuid4())
    read, write = token_hex(32), token_hex(32)
    monkeypatch.setenv(api.ACL_POLICY_READ, read)
    monkeypatch.setenv(api.ACL_POLICY_WRITE, write)
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE tenants(id uuid PRIMARY KEY, is_active boolean)")
        db.execute(text("INSERT INTO tenants VALUES (:a,true),(:b,true)"), dict(a=tenant, b=other))
        db.exec_driver_sql(migration_sql("0054.sql"))

    with TestClient(app) as client:
        def post(action, body, token=write, header=tenant, status=200):
            response = client.post("/hypermesh/internal/acl/policies/" + action, json=body,
                                   headers={"Authorization": "Bearer " + token, "X-Tenant-ID": header})
            assert response.status_code == status, response.text
            if status == 200:
                assert response.headers["cache-control"] == "no-store"
                assert response.json()["tenant_id"] == header
            return response.json()

        target = dict(tenant_id=tenant)
        body = dict(target, ptype="p", rule=["alice", "resource", "read"], actor_sub="admin")
        post("list", target, status=403)
        post("add", body, read, status=403)
        post("add", body, header=other, status=403)
        post("add", dict(body, rule=["a"]*7), status=422)
        post("add", body, status=503)
        assert post("list", target, read)["rules"] == []
        with engine.begin() as db:
            db.exec_driver_sql("CREATE TABLE service_outbox(id uuid PRIMARY KEY, tenant_id uuid, envelope jsonb)")
        first = post("add", body)["rule"]
        assert post("add", body)["rule"] == first
        assert first["v3"] is None
        longer = post("add", dict(body, rule=body["rule"] + [""]))["rule"]
        assert longer["id"] > first["id"]
        assert post("list", target, read)["rules"] == [first, longer]
        assert post("list", dict(tenant_id=other), read, other)["rules"] == []
        post("remove", dict(body, tenant_id=other), header=other, status=404)
        assert post("remove", body)["rule"] == first
        post("remove", body, status=404)
        assert post("list", target, read)["rules"] == [longer]
        with engine.begin() as db:
            rows = db.execute(text("SELECT id,envelope FROM service_outbox")).all()
            assert len(rows) == 3
            key = f"acl-service:{tenant}:{api.UPDATED}:{first['id']}:removed:admin"
            removed = dict(rows)[uuid.uuid5(uuid.NAMESPACE_URL, key)]
            assert removed["payload"]["operation"] == "removed"
            db.execute(text("UPDATE tenants SET is_active=false WHERE id=:id"), {"id": tenant})
        post("list", target, read, status=403)
        post("add", body, status=403)


def test_acl_user_created_atomic_delivery(owner_schema, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from current_schema import migration_sql
    from hypermesh_service import acl_user_created as api

    engine, _ = owner_schema
    tenant, subject = str(uuid.uuid4()), str(uuid.uuid4())
    event = str(uuid.uuid5(uuid.NAMESPACE_URL, f"user-service:{tenant}:user.created.v1:{subject}"))
    payload = dict(tenant_id=tenant, user_id=subject, email="member@example.com", display_name=None)
    envelope = dict(schema_version=1, service="user-service", event_type="user.created.v1",
                    tenant_id=tenant, occurred_at="2026-01-01T00:00:00Z", payload=payload)
    body = dict(event_id=event, envelope=envelope)
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    token = token_hex(32)
    monkeypatch.setenv(api.ACL_CREATED, token)
    headers = {"Authorization": "Bearer " + token, "X-Tenant-ID": tenant, "Idempotency-Key": event}
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE tenants(id uuid PRIMARY KEY, is_active boolean)")
        db.execute(text("INSERT INTO tenants VALUES (:id,true)"), {"id": tenant})
        db.exec_driver_sql(migration_sql("0054.sql"))
        db.exec_driver_sql(migration_sql("0057.sql"))
    with TestClient(app, headers=headers) as client:
        def post(**kw):
            return client.post("/hypermesh/internal/acl/user-created", json=body, **kw)

        assert post(headers={"Authorization": "Bearer invalid"}).status_code == 403
        assert post(headers={"X-Tenant-ID": str(uuid.uuid4())}).status_code == 403
        assert post(headers={"Idempotency-Key": str(uuid.uuid4())}).status_code == 403
        payload["tenant_id"] = str(uuid.uuid4())
        assert post().status_code == 400
        payload["tenant_id"] = tenant
        payload["user_id"] = str(uuid.uuid4())
        assert post().status_code == 400
        payload["user_id"] = subject
        # Ensure the rollback reaches the missing outbox, not an earlier statement.
        with pytest.raises(ProgrammingError, match="service_outbox"):
            with engine.begin() as db:
                api.apply(db, uuid.UUID(tenant), subject, uuid.UUID(event), "a"*64)
        assert post().status_code == 503
        with engine.begin() as db:
            assert not db.scalar(text("SELECT count(*) FROM consumer_event_inbox"))
            assert not db.scalar(text("SELECT count(*) FROM acl_casbin_rules"))
            db.exec_driver_sql("CREATE TABLE service_outbox(id uuid PRIMARY KEY, tenant_id uuid, envelope jsonb)")
        for duplicate in (False, True):
            response = post()
            assert response.json() == dict(event_id=event, committed=True, duplicate=duplicate)
            assert response.headers["cache-control"] == "no-store"
        payload["email"] = "changed@example.com"
        assert post().status_code == 409
    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :id, true)"), {"id": tenant})
        assert db.execute(text("SELECT ptype,v0,v1,v2 FROM acl_casbin_rules")).one() == (
            "p", subject, "user_profile", "read")
        assert set(db.execute(text("SELECT envelope FROM consumer_event_inbox")).scalar_one()) == {"sha256"}
        notification = db.execute(text("SELECT envelope FROM service_outbox")).scalar_one()
        assert notification["event_type"] == api.UPDATED
        assert notification["payload"]["rule_preview"] == f"p,{subject},user_profile,read"


def test_gateway_control_member_revocation(owner_schema, monkeypatch):
    from hypermesh_service import marketplace_fixture as fixture

    engine, _ = owner_schema
    monkeypatch.setenv("PLANE_TEST_GATEWAY_CONTROL_SUBJECT", fixture.CONTROL_SUBJECT)
    with engine.begin() as db:
        db.exec_driver_sql((Path(schema_startup.__file__).parent / "migrations/0053.sql").read_text())
    fixture.reconcile(engine, control=True)
    fixture.reconcile(engine, control=True)
    with engine.begin() as db:
        assert fixture.current_control(db)
        assert db.execute(text(
            "SELECT u.id, u.keycloak_sub, m.can_purchase FROM users u "
            "JOIN identity_org_memberships m ON m.user_id=u.id AND m.tenant_id=u.tenant_id "
            "WHERE u.tenant_id=:tenant"
        ), {"tenant": uuid.UUID(fixture.CONTROL)}).one() == (
            uuid.UUID(fixture.CONTROL_SUBJECT), fixture.CONTROL_SUBJECT, False
        )
        db.execute(text("INSERT INTO operator_bans(id,tenant_id,subject_kind,subject_id,reason,created_by,created_at) "
                        "VALUES (:ban,:tenant,'user',:uid,'test','operator',now())"),
                   dict(ban=uuid.uuid4(), tenant=fixture.CONTROL, uid=fixture.CONTROL_SUBJECT))
        assert not fixture.current_control(db)
        db.exec_driver_sql("DELETE FROM operator_bans")
        assert fixture.current_control(db)
        db.exec_driver_sql("UPDATE identity_org_memberships SET active=false")
    fixture.reconcile(engine, control=True)
    with engine.begin() as db:
        assert not fixture.current_control(db)


def test_gateway_control_replay_and_conflict(owner_schema):
    from hypermesh_service.marketplace_fixture import CONTROL, CONTROL_ORG, reconcile

    engine, _ = owner_schema
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE tenants(id uuid PRIMARY KEY, name text UNIQUE, is_active boolean)")
        db.exec_driver_sql("CREATE TABLE organizations(id uuid PRIMARY KEY, tenant_id uuid, legal_name text)")
    reconcile(engine, control=True)
    reconcile(engine, control=True)
    with engine.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM tenants WHERE is_active")) == 2
        assert str(db.scalar(text("SELECT tenant_id FROM organizations WHERE id=:id"), {"id": CONTROL_ORG})) == CONTROL
        db.execute(text("UPDATE tenants SET is_active=false WHERE id=:id"), {"id": CONTROL})
    with pytest.raises(ValueError, match="inactive"):
        reconcile(engine, control=True)


def test_marketplace_atomic_replay_and_conflicts(owner_schema):
    from hypermesh_service.marketplace_fixture import reconcile

    engine, _ = owner_schema
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE tenants(id uuid PRIMARY KEY, name text UNIQUE, is_active boolean)")
        db.exec_driver_sql("CREATE TABLE organizations(id uuid PRIMARY KEY, tenant_id uuid, legal_name text)")
    reconcile(engine)
    reconcile(engine)
    with engine.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM tenants WHERE is_active")) == 1
        assert db.scalar(text("SELECT count(*) FROM organizations WHERE legal_name='Primary TEST organization'")) == 1
        db.exec_driver_sql("UPDATE tenants SET is_active=false")
    with pytest.raises(ValueError, match="inactive"):
        reconcile(engine)
    with engine.begin() as db:
        assert not db.scalar(text("SELECT is_active FROM tenants"))
        db.exec_driver_sql("DELETE FROM tenants")
        db.exec_driver_sql("UPDATE organizations SET legal_name='unrelated'")
    with pytest.raises(ValueError, match="organization"):
        reconcile(engine)
    with engine.begin() as db:
        assert not db.scalar(text("SELECT count(*) FROM tenants"))
        assert db.scalar(text("SELECT legal_name FROM organizations")) == "unrelated"


@pytest.mark.parametrize("channel,minimum,maximum,rate", [
    ("first-contact", 94, 8192, 10), ("contact-lanes", 32, 65536, 30),
])
def test_acl_lane_storage(owner_schema, monkeypatch, channel, minimum, maximum, rate):
    import base64
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from current_schema import migration_sql
    from hypermesh_service import acl_lanes as api

    engine, _ = owner_schema
    with engine.begin() as db:
        db.exec_driver_sql(migration_sql("0071.sql"))
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    token = token_hex(32)
    monkeypatch.setenv(api.ACL_LANES, token)
    lane = dict(channel=channel, lane_id=token_hex(32))
    root = "/hypermesh/internal/acl/lanes/"
    with TestClient(app, headers={"Authorization": "Bearer " + token}) as client:
        def append(data, status=200):
            encoded = base64.b64encode(data).decode("ascii")
            response = client.post(root + "append", json=dict(lane, ciphertext=encoded))
            assert response.status_code == status, response.text
            if status == 200:
                assert response.json() == dict(lane, id=hashlib.sha256(data).hexdigest())
            if status == 429:
                assert response.headers["retry-after"] == "60"

        def read(**changes):
            target = {**lane, **changes}
            response = client.post(root + "read", json=target)
            assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
            assert response.json()["lane_id"] == target["lane_id"]
            return response.json()["messages"]

        assert client.post(root + "read", json=lane, headers={"Authorization": "Bearer wrong"}).status_code == 403
        assert client.post(root + "append", json=dict(lane, ciphertext="!")).status_code == 400
        append(b"x" * (minimum - 1), 400)
        append(b"x" * (maximum + 1), 400)
        first = b"x" * maximum
        append(first)
        with engine.begin() as db:
            expiry = db.scalar(text("SELECT expires_at FROM sociacl_lane_messages"))
        for i in range(rate - 1):
            append(bytes([i]) * minimum)
        append(first)
        append(b"z" * minimum, 429)
        rows = read()
        assert len(rows) == rate
        assert rows[0]["ciphertext"] == base64.b64encode(first).decode("ascii")
        assert read(lane_id=token_hex(32)) == []
        assert read(channel="first-contact" if channel == "contact-lanes" else "contact-lanes") == []
        with engine.begin() as db:
            assert db.scalar(text("SELECT min(expires_at) FROM sociacl_lane_messages")) == expiry
            db.exec_driver_sql("UPDATE sociacl_lane_messages SET created_at=now()-interval '8 days', "
                               "expires_at=now()-interval '1 day'")
        assert read() == []
        append(first)
        assert read() == rows[:1]
        with engine.begin() as db:
            assert db.scalar(text("SELECT count(*) FROM sociacl_lane_messages")) == 1


def test_staged_host_setup_read_only(owner_schema, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from types import SimpleNamespace
    from hypermesh_service import private_data
    from hypermesh_service.startup_lease import ISSUER

    engine, _ = owner_schema
    app = FastAPI()
    app.include_router(private_data.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    tenant = "8f8e8d8c-7b6a-4a59-8c3d-2e1f0a9b8c7d"
    token = hashlib.sha256(b"host-setup-ci").hexdigest()
    monkeypatch.setenv("PLANE_USER_HOST_SETUP_TOKEN", token)
    monkeypatch.setenv("KEYCLOAK_ISSUER", ISSUER)
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    params = dict(tenant=tenant, **{k: str(uuid.uuid4()) for k in ("subject", "member", "org", "role", "grp", "link", "ban")})
    query = dict(tenant_id=tenant, subject=params["subject"], request_id=str(uuid.uuid4()))
    headers = {"Authorization": "Bearer " + token, "X-Tenant-ID": tenant}
    path = "/hypermesh/internal/user/host-setup"
    with engine.begin() as db:
        db.exec_driver_sql((Path(schema_startup.__file__).parent / "migrations/0053.sql").read_text())
        db.exec_driver_sql("CREATE TABLE host_organization_bindings(tenant_id uuid,keycloak_sub text,organization_id uuid)")
        for sql in (
            "INSERT INTO tenants(id,name,is_active) VALUES (:tenant,'market',true)",
            "INSERT INTO organizations(id,tenant_id,legal_name) VALUES (:org,:tenant,'lab')",
            "INSERT INTO users(id,tenant_id,keycloak_sub,first_name,last_name,email,gender,is_active) "
            "VALUES (:member,:tenant,:subject,'A','B','a@example.org','unknown',true)",
            "INSERT INTO roles(id,tenant_id,name) VALUES (:role,:tenant,'host')",
            "INSERT INTO groups(id,tenant_id,name,role_id) VALUES (:grp,:tenant,'hosts',:role)",
            "INSERT INTO user_group_memberships(id,tenant_id,user_id,group_id) VALUES (:link,:tenant,:member,:grp)",
            "INSERT INTO identity_org_memberships VALUES (:tenant,:org,:member,'member',false,true)",
        ):
            db.execute(text(sql), params)
    with TestClient(app) as client:
        def read():
            reply = client.post(path, json=query, headers=headers)
            assert reply.status_code == 200
            return reply.json()["membership"]

        assert read() is None
        with engine.begin() as db:
            db.execute(text("INSERT INTO host_organization_bindings VALUES (:tenant,:subject,:org)"), params)
        # A role named host is insufficient. Registration checks the group name.
        assert read() is None
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE groups SET name='Host'")
            db.exec_driver_sql("UPDATE roles SET name='unrelated'")
        assert read() == dict(user_id=params["member"], organization_id=params["org"])
        assert client.post(path, json=query, headers={"Authorization": headers["Authorization"]}).status_code == 403
        with engine.begin() as db:
            db.execute(text("INSERT INTO operator_bans(id,tenant_id,subject_kind,subject_id,reason,created_by,created_at) "
                            "VALUES (:ban,:tenant,'group',:grp,'test','operator',now())"), params)
        assert read() is None
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE operator_bans SET lifted_at=now(),lifted_by='operator',lift_reason='test'")
            db.exec_driver_sql("UPDATE tenants SET is_active=false")
        assert read() is None
        monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "production")
        assert client.post(path, json=query, headers=headers).status_code == 403


@pytest.fixture
def directory_membership(owner_schema):
    engine, _ = owner_schema
    ids = {key: uuid.uuid4() for key in ("tenant", "other", "role", "group_id", "person", "link")}
    with engine.begin() as db:
        db.exec_driver_sql((Path(schema_startup.__file__).parent / "migrations/0053.sql").read_text())
        db.execute(text("INSERT INTO tenants(id,name,is_active) VALUES (:tenant,'one',true),(:other,'two',true)"), ids)
        db.execute(text("INSERT INTO roles(id,tenant_id,name) VALUES (:role,:tenant,'member')"), ids)
        db.execute(text("INSERT INTO groups(id,tenant_id,name,role_id) VALUES (:group_id,:tenant,'team',:role)"), ids)
        db.execute(text("""
            INSERT INTO users(id,tenant_id,keycloak_sub,first_name,last_name,email,gender,is_active)
            VALUES (:person,:tenant,'verified','A','B','member@example.org','unknown',true)
        """), ids)
        db.execute(text("""
            INSERT INTO user_group_memberships(id,tenant_id,user_id,group_id)
            VALUES (:link,:tenant,:person,:group_id)
        """), ids)
    return engine, ids


def test_tenant_role(directory_membership, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import tenant_directory as api

    engine, ids = directory_membership
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    write, read = token_hex(32), token_hex(32)
    monkeypatch.setenv(api.USER_TENANT_ROLE, write)
    monkeypatch.setenv(api.USER_TENANT_DIRECTORY, read)
    ids["foreign"] = uuid.uuid4()
    with engine.begin() as db:
        db.execute(text("INSERT INTO roles(id,tenant_id,name) VALUES (:foreign,:other,'member')"), ids)
    tenant = str(ids["tenant"])
    with TestClient(app) as client:
        def change(status, op="assign", role=ids["role"], header=tenant, token=write, **extra):
            query = dict(tenant_id=tenant, user_id=str(ids["person"]), role_id=str(role), operation=op)
            response = client.post("/hypermesh/internal/user/tenant-role", json={**query, **extra},
                                   headers={"X-Tenant-ID": header, "Authorization": "Bearer " + token})
            assert response.status_code == status, response.text
            if status == 200:
                assert response.headers["cache-control"] == "no-store"
                data = response.json()
                assert all(data[k] == v for k, v in query.items())
                assert data["user"]["id"] == query["user_id"]
                assert data["user"]["role_id"] == (str(role) if op == "assign" else None)
                assert "keycloak_sub" not in data["user"]

        change(403, token=read)
        change(403, header=str(ids["other"]))
        change(422, op="replace")
        change(404, user_id=str(uuid.uuid4()))
        change(424, role=ids["foreign"])
        change(200)
        change(409)
        change(409, "remove", uuid.uuid4())
        change(200, "remove")
        change(409, "remove")
        with engine.begin() as db:
            db.execute(text("UPDATE users SET deleted_at=now() WHERE id=:person"), ids)
        change(404)


def test_tenant_profile(directory_membership, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import tenant_directory as api

    engine, ids = directory_membership
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    token = token_hex(32)
    monkeypatch.setenv(api.USER_TENANT_DIRECTORY, token)
    tenant = str(ids["tenant"])
    with TestClient(app) as client:
        def lookup(subject="verified", scope=tenant, header=None, credential=token, status=200):
            query = dict(tenant_id=scope, subject=subject)
            response = client.post("/hypermesh/internal/user/tenant-profile", json=query, headers={
                "X-Tenant-ID": header or scope, "Authorization": "Bearer " + credential})
            assert response.status_code == status
            if status == 200:
                assert response.headers["cache-control"] == "no-store"
                data = response.json()
                assert data == dict(query, user=data["user"])
                return data["user"]

        lookup(credential=token_hex(32), status=403)
        lookup(header=str(ids["other"]), status=403)
        lookup(subject=" ", status=422)
        def batch(scopes, status=200, header=None, bearer=token):
            query = dict(subject="verified", tenant_ids=scopes)
            reply = client.post("/hypermesh/internal/user/tenant-profiles", json=query, headers={
                "X-Tenant-IDs": header or ",".join(scopes), "Authorization": "Bearer " + bearer})
            assert reply.status_code == status
            if status == 200:
                assert reply.headers["cache-control"] == "no-store"
                assert reply.json() == dict(query, active=reply.json()["active"])
                return reply.json()["active"]

        other = str(ids["other"])
        assert batch([tenant, other]) == [True, False]
        assert batch([other, tenant]) == [False, True]
        batch([tenant], 403, bearer=token_hex(32))
        batch([tenant, other], 403, header=tenant)
        batch([tenant, tenant], 422)
        batch([tenant] * 129, 422)
        profile = lookup()
        assert profile["id"] == str(ids["person"]) and profile["tenant_id"] == tenant
        assert "password" not in profile and "keycloak_sub" not in profile
        assert lookup(scope=str(ids["other"])) is None
        for alias in ("member@example.org", str(ids["person"]), " verified "):
            assert lookup(alias) is None
        with engine.begin() as db:
            db.execute(text("UPDATE users SET is_active=false WHERE id=:person"), ids)
        assert batch([tenant]) == [False]
        assert lookup() is None
        with engine.begin() as db:
            db.execute(text("UPDATE users SET is_active=true, deleted_at=now() WHERE id=:person"), ids)
        assert lookup() is None
        with engine.begin() as db:
            db.execute(text("UPDATE tenants SET is_active=false WHERE id=:tenant"), ids)
        lookup(status=403)


def test_tenant_users(directory_membership, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import tenant_directory as api

    engine, ids = directory_membership
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    token = token_hex(32)
    monkeypatch.setenv(api.USER_TENANT_DIRECTORY, token)
    with engine.begin() as db:
        db.execute(text("""
            INSERT INTO users(id,tenant_id,first_name,last_name,email,gender,is_active,deleted_at)
            VALUES (:a,:tenant,'Alex','West','a@example.org','unknown',false,NULL),
                   (:b,:other,'Alex','West','b@example.org','unknown',true,NULL),
                   (:c,:tenant,'Alex','West','c@example.org','unknown',true,now())
        """), dict(ids, a=uuid.uuid4(), b=uuid.uuid4(), c=uuid.uuid4()))
    tenant = str(ids["tenant"])
    with TestClient(app) as client:
        def read(status=200, header=tenant, secret=token, **changes):
            query = dict(tenant_id=tenant, **changes)
            response = client.post("/hypermesh/internal/user/tenant-users", json=query, headers={
                "Authorization": "Bearer " + secret, "X-Tenant-ID": header})
            assert response.status_code == status, response.text
            if status == 200:
                assert response.headers["cache-control"] == "no-store"
                assert all(response.json()[key] == value for key, value in query.items())
                return response.json()

        read(403, header=str(ids["other"]))
        read(403, secret=token_hex(32))
        read(422, limit=True)
        read(422, limit=501)
        page = read(limit=0)
        assert page["total"] == 2 and page["items"] == []
        for term in (" alex ", "WEST", "a@"):
            page = read(q=term)
            assert page["total"] == 1 and page["items"][0]["is_active"] is False
        page = read(offset=1, limit=1)
        assert page["total"] == 2
        assert page["items"] == [dict(id=str(ids["person"]), tenant_id=tenant, email="member@example.org",
                                      first_name="A", last_name="B", gender="unknown", is_active=True,
                                      deleted_at=None, sociacl_attributes=None, role_id=None)]


def test_user_group_membership(directory_membership, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import private_data as api

    engine, ids = directory_membership
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    token = token_hex(32)
    monkeypatch.setenv(api.USER_MEMBERSHIP, token)
    with TestClient(app, headers={"Authorization": "Bearer " + token}) as client:
        def check(expected, **changes):
            body = dict(tenant_id=str(ids["tenant"]), group_id=str(ids["group_id"]), subject="verified")
            response = client.post("/hypermesh/internal/user/group-membership", json={**body, **changes})
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            assert response.json() == {"member": expected}

        check(True)
        check(False, tenant_id=str(ids["other"]))
        check(False, group_id=str(uuid.uuid4()))
        check(False, subject=str(ids["person"]))
        for sql in ("UPDATE users SET is_active=false",
                    "UPDATE users SET is_active=true, deleted_at=now()",
                    "UPDATE users SET deleted_at=NULL, tenant_id=:other"):
            with engine.begin() as db:
                db.execute(text(sql), ids)
            check(False)


def test_current_tenant_switch(owner_schema, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from types import SimpleNamespace
    from hypermesh_service import marketplace_fixture as fixture, private_data
    from hypermesh_service.startup_lease import ISSUER

    engine, _ = owner_schema
    with engine.begin() as db:
        db.exec_driver_sql((Path(schema_startup.__file__).parent / "migrations/0053.sql").read_text())
    app = FastAPI()
    app.include_router(private_data.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    token = hashlib.sha256(b"tenant-switch-ci").hexdigest()
    monkeypatch.setenv("PLANE_USER_TENANT_SWITCH_TOKEN", token)
    monkeypatch.setenv("KEYCLOAK_ISSUER", ISSUER)
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    query = dict(tenant_id=fixture.TENANT, subject=fixture.PAYER, request_id=str(uuid.uuid4()))
    headers = {"Authorization": "Bearer " + token, "X-Tenant-ID": fixture.TENANT}
    path = "/hypermesh/internal/user/tenant-switch-current"
    with TestClient(app) as client:
        def grant(**changes):
            response = client.post(path, json={**query, **changes}, headers=headers)
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            assert response.json()["request_id"] == query["request_id"]
            return response.json()["grant"]

        assert client.post(path, json=query).status_code == 403
        assert client.post(path, json=query, headers={**headers, "X-Tenant-ID": str(uuid.uuid4())}).status_code == 403
        assert grant() is None
        fixture.reconcile(engine, payer=fixture.PAYER)
        fixture.reconcile(engine, payer=fixture.PAYER)
        assert grant() == dict(user_id=fixture.PAYER, role_name="user", permissions=[], groups=[])
        assert grant(subject=str(uuid.uuid4())) is None
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE identity_org_memberships SET active=false")
        fixture.reconcile(engine, payer=fixture.PAYER)
        assert grant() is None
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE identity_org_memberships SET active=true")
            db.execute(text("INSERT INTO operator_bans(id,tenant_id,subject_kind,subject_id,reason,created_by,created_at) "
                            "VALUES (:ban,:tenant,'user',:payer,'test','operator',now())"),
                       dict(ban=uuid.uuid4(), tenant=fixture.TENANT, payer=fixture.PAYER))
        assert grant() is None
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE operator_bans SET lifted_at=now(),lifted_by='operator',lift_reason='test'")
            db.exec_driver_sql("UPDATE users SET is_active=false")
        assert grant() is None
        monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "production")
        assert client.post(path, json=query, headers=headers).status_code == 403


def test_group_changes_and_outbox(directory_membership, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import private_data, user_memberships

    engine, ids = directory_membership
    app = FastAPI()
    app.include_router(user_memberships.router)
    app.include_router(private_data.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    read, write = token_hex(32), token_hex(32)
    monkeypatch.setenv(private_data.USER_MEMBERSHIP, read)
    monkeypatch.setenv(user_memberships.USER_MEMBERSHIP_WRITE, write)
    tenant = str(ids["tenant"])
    actor = str(uuid.uuid4())
    path = "/hypermesh/internal/user/group-membership"
    query = dict(tenant_id=tenant, group_id=str(ids["group_id"]))
    with TestClient(app) as client:
        def change(operation, status, *, token=write, header=tenant, **fields):
            body = dict(query, operation=operation, user_id=str(ids["person"]), actor_id=actor)
            headers = {"Authorization": "Bearer " + token, "X-Tenant-ID": header}
            response = client.post(path + "/change", json={**body, **fields}, headers=headers)
            assert response.status_code == status, response.text
            return response.json().get("id")

        def member():
            response = client.post(path, json=dict(query, subject="verified"),
                                   headers={"Authorization": "Bearer " + read})
            assert response.status_code == 200
            return response.json()["member"]

        change("remove", 403, token=read)
        change("remove", 403, header=str(ids["other"]))
        change("remove", 404, header=str(ids["other"]), tenant_id=str(ids["other"]))
        with engine.begin() as db:
            db.exec_driver_sql("CREATE TABLE service_tenants(tenant_id uuid PRIMARY KEY)")
        change("remove", 503)  # Missing outbox must roll back the delete.
        assert member() is True
        with engine.begin() as db:
            db.exec_driver_sql("CREATE TABLE service_outbox(id uuid PRIMARY KEY, tenant_id uuid, envelope jsonb, created_at timestamptz DEFAULT now(), delivered_at timestamptz)")
        assert change("remove", 200) == str(ids["link"])
        assert member() is False
        change("remove", 404)
        change("add", 404, group_id=str(uuid.uuid4()))
        second = change("add", 200)
        assert second and second != str(ids["link"])
        assert member() is True
        change("add", 409)
        assert change("remove", 200) == second
        assert member() is False
        with engine.begin() as db:
            events = dict(db.execute(text("SELECT id,envelope FROM service_outbox")).all())
        assert len(events) == 3
        for verb, link in [("removed", ids["link"]), ("added", second), ("removed", second)]:
            kind = f"group.member.{verb}.v1"
            event = events[uuid.uuid5(uuid.NAMESPACE_URL, f"user-service:{tenant}:{kind}:{link}")]
            assert event["service"] == "user-service" and event["event_type"] == kind
            assert event["payload"] == {**query, "user_id": str(ids["person"]), f"{verb}_by_user_id": actor}


    from hypermesh_service.owner_event_relay import relay_membership_batch

    sent = []

    def fail(identifier, envelope):
        sent.append(identifier)
        raise RuntimeError("Unavailable")

    with engine.begin() as db:
        assert db.scalar(text("SELECT tenant_id FROM service_tenants")) == ids["tenant"]
    with pytest.raises(RuntimeError, match="Unavailable"):
        relay_membership_batch(engine, ids["tenant"], fail)

    def deliver(identifier, envelope):
        sent.append(identifier)

    assert relay_membership_batch(engine, ids["other"], deliver) == 0
    assert relay_membership_batch(engine, ids["tenant"], deliver) == 3
    assert sent[0] == sent[1] and set(sent) == set(events)
    assert relay_membership_batch(engine, ids["tenant"], deliver) == 0


def test_ai_measurement_replay_and_tenant_policy(owner_schema):
    engine, _ = owner_schema
    tenant, other, actor, operation = (uuid.uuid4() for _ in range(4))
    with engine.begin() as db:
        db.exec_driver_sql((Path(schema_startup.__file__).parent / "migrations/0074.sql").read_text())
        for table in ("plane_ai_usage", "plane_ai_budget_audit", "plane_ai_entitlements", "ai_accounting_requests"):
            assert db.scalar(text("SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE oid=to_regclass(:name)"),
                             dict(name=table))
        insert = text("""INSERT INTO plane_ai_budget_audit VALUES (:tenant,:operation,:actor,'accepted',0)
                         ON CONFLICT DO NOTHING RETURNING operation_id""")
        args = dict(tenant=tenant, operation=operation, actor=actor)
        db.execute(text("SELECT set_config('app.current_tenant_id',:t,true)"), dict(t=str(tenant)))
        assert db.scalar(insert, args) == operation
        assert db.scalar(insert, args) is None
        db.execute(text("SELECT set_config('app.current_tenant_id',:t,true)"), dict(t=str(other)))
        if not db.scalar(text("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user")):
            assert db.scalar(text("SELECT count(*) FROM plane_ai_budget_audit")) == 0


@pytest.mark.asyncio
async def test_ai_atomic_finish(owner_schema):
    from controlplane_accounting import Scope
    from hypermesh_service.ai_journal import PostgresJournal
    from controlplane_events.outbox import OUTBOX_DDL

    engine, _ = owner_schema
    tenant, actor, operation = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    scope = Scope(str(tenant), str(actor))
    with engine.begin() as db:
        db.exec_driver_sql(COMMON_DDL)
        db.exec_driver_sql(OUTBOX_DDL)
        db.exec_driver_sql((Path(schema_startup.__file__).parent / "migrations/0074.sql").read_text())
    url = engine.url.set(drivername="postgresql").render_as_string(hide_password=False)
    journal = PostgresJournal(url)
    await journal.create(scope, operation, {
        "stage": "measured", "model": "fixture",
        "result": {"input_tokens": 4, "output_tokens": 2, "outcome": "complete"},
    })
    update = dict(stage="complete", accounting_status="accepted", unfunded_tokens=0)
    # Refusing the audit insert must also roll back the request transition.
    from controlplane_accounting import AccountingError
    with engine.begin() as db:
        db.exec_driver_sql("ALTER TABLE plane_ai_budget_audit ADD CONSTRAINT refuse CHECK (false)")
    with pytest.raises(AccountingError, match="unavailable"):
        await journal.transition(scope, operation, "measured", update)
    assert (await journal.read(scope, operation))["stage"] == "measured"
    with engine.begin() as db:
        db.exec_driver_sql("ALTER TABLE plane_ai_budget_audit DROP CONSTRAINT refuse")
    for _ in range(2):
        await journal.transition(scope, operation, "measured", update)
    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id',:t,true)"), dict(t=str(tenant)))
        assert db.scalar(text("SELECT count(*) FROM plane_ai_budget_audit")) == 1
        row = db.execute(text("SELECT * FROM plane_ai_usage")).one()
        event = db.execute(text("SELECT * FROM service_outbox")).one()
        assert event.envelope["payload"]["input_tokens"] == 4
        assert event.envelope["correlation_id"] == str(row.id)
        assert event.delivered_at is None
    from hypermesh_service.owner_event_relay import relay_ai_batch
    attempts = []

    def send(identifier, envelope):
        attempts.append(identifier)
        if len(attempts) == 1:
            raise OSError("fixture outage")

    with pytest.raises(OSError):
        relay_ai_batch(engine, tenant, send)
    assert relay_ai_batch(engine, tenant, send) == 1
    assert relay_ai_batch(engine, tenant, send) == 0
    assert attempts == [event.id, event.id]


def test_customer_usage_postgres(owner_schema, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from secrets import token_hex
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import marketplace_fixture as fixture, payment_history, payment_usage

    engine, _ = owner_schema
    ddl = (Path(schema_startup.__file__).parent / "migrations/0055.sql").read_text()
    with engine.begin() as db:
        db.exec_driver_sql(ddl.split("CREATE TABLE billing_tax_orders")[0])
        db.exec_driver_sql((Path(schema_startup.__file__).parent / "migrations/0076.sql").read_text())
        db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": fixture.TENANT})
        for _ in range(2):
            fixture.prepare_usage(db, fixture.USAGE_COMMITMENT)

    app = FastAPI()
    app.state.hm_persist = SimpleNamespace(engine=engine)
    app.include_router(payment_usage.router)
    app.include_router(payment_history.router)
    token, reader = token_hex(32), token_hex(32)
    monkeypatch.setenv(payment_usage.USAGE, token)
    monkeypatch.setenv(payment_history.HISTORY, reader)
    root = "/hypermesh/internal/payments/" + fixture.TENANT
    body = dict(subject=fixture.PAYER, quantity=7, identifier="sample", listing_id=str(uuid.uuid4()),
                commitment_billing_record_id=fixture.USAGE_COMMITMENT)
    writer = {"Authorization": "Bearer " + token}
    history = {"Authorization": "Bearer " + reader}
    with TestClient(app) as client:
        def post(data):
            return client.post(root + "/usage", json=data, headers=writer)

        assert client.post(root + "/usage", json=body, headers=history).status_code == 403
        assert post(dict(body, event_name="unsupported")).status_code == 422
        assert post(dict(body, subject="other")).status_code == 404
        foreign = "/hypermesh/internal/payments/" + str(uuid.uuid4()) + "/usage"
        assert client.post(foreign, json=body, headers=writer).status_code == 404
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(post, [body, body]))
        assert [r.status_code for r in replies] == [200, 200]
        assert replies[0].json() == replies[1].json()
        billing = replies[0].json()["billing_record_id"]
        assert post(dict(body, quantity=8)).status_code == 409
        assert post(dict(body, listing_id=None)).status_code == 409
        assert post(dict(body, commitment_billing_record_id=billing)).status_code == 404
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": fixture.TENANT})
            lease = uuid.uuid4()
            db.execute(text("""
                INSERT INTO billing_records (id, tenant_id, scope, actor, payment_type, currency, status, metadata)
                SELECT :lease, tenant_id, 'lease', actor, payment_type, currency, 'succeeded', metadata
                FROM billing_records WHERE id=:parent
            """), dict(lease=lease, parent=fixture.USAGE_COMMITMENT))
        assert post(dict(body, commitment_billing_record_id=str(lease), identifier="lease")).status_code == 404
        for subject, expected in ((fixture.PAYER, 3), ("other", 0)):
            page = client.post(root + "/history", json=dict(subject=subject), headers=history).json()
            assert page["total"] == expected
            assert (billing in {row["id"] for row in page["items"]}) == bool(expected)
        unkeyed = [post(dict(body, identifier=None)) for _ in range(2)]
        assert [r.status_code for r in unkeyed] == [200, 200]
        assert len({r.json()["billing_record_id"] for r in unkeyed}) == 2
        # Different parents do not share the parent row lock.
        second = uuid.uuid4()
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": fixture.TENANT})
            db.execute(text("""
                INSERT INTO billing_records (id, tenant_id, scope, actor, payment_type, currency, status, metadata)
                SELECT :second, tenant_id, scope, actor, payment_type, currency, status, metadata
                FROM billing_records WHERE id=:parent
            """), dict(second=second, parent=fixture.USAGE_COMMITMENT))
        first = dict(body, identifier="race")
        other = dict(first, commitment_billing_record_id=str(second))
        with ThreadPoolExecutor(max_workers=2) as pool:
            race = list(pool.map(post, [first, other]))
        assert sorted(r.status_code for r in race) == [200, 409]
        for submission, reply in zip([first, other], race, strict=True):
            assert post(submission).json() == reply.json()
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": fixture.TENANT})
            db.execute(text("UPDATE billing_records SET metadata=metadata || jsonb_build_object('failure_settled', true) "
                            "WHERE id=:id"), {"id": fixture.USAGE_COMMITMENT})
        assert post(dict(body, identifier="after-refund")).status_code == 400


def test_http_producer_inbox(owner_schema, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import producer_inbox as inbox

    engine, _ = owner_schema
    with engine.begin() as db:
        db.exec_driver_sql((Path(schema_startup.__file__).parent / "migrations/0057.sql").read_text())
    app = FastAPI()
    app.include_router(inbox.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    token, other = token_hex(32), token_hex(32)
    monkeypatch.setenv(inbox.TURN_EVENTS, token)
    monkeypatch.setenv(inbox.AI_EVENTS, other)
    tenant, event = str(uuid.uuid4()), str(uuid.uuid4())
    body = {"event_id": event, "envelope": {
        "event_type": "turn.allocate.v1", "tenant_id": tenant, "service": "turn",
        "occurred_at": "2026-12-27T12:00:00+00:00",
        "payload": {"ttl_sec": 300, "expires_at": "2026-12-27T12:05:00+00:00",
                    "client_id": "fixture", "relay_host": "relay.invalid", "grant_kind": "api_key"}}}
    with TestClient(app) as client:
        def send():
            return client.post("/events", json=body)
        assert send().status_code == 401
        client.headers.update({"Authorization": "Bearer " + other, "Idempotency-Key": event})
        assert send().status_code == 403
        client.headers["Authorization"] = "Bearer " + token
        assert send().json() == {"event_id": event, "committed": True, "duplicate": False}
        assert send().json()["duplicate"] is True
        body["envelope"]["tenant_id"] = str(uuid.uuid4())
        assert send().status_code == 409
        body["envelope"]["tenant_id"] = tenant
        body["envelope"]["payload"]["ttl_sec"] = 250
        assert send().status_code == 409
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id',:t,true)"), dict(t=tenant))
            assert db.scalar(text("SELECT count(*) FROM consumer_event_inbox")) == 1


def test_group_creation(directory_membership, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import group_creation as api
    from hypermesh_service.data_credentials import USER_GROUP_DIRECTORY, USER_MEMBERSHIP_WRITE

    engine, ids = directory_membership
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    create, read, membership = (token_hex(32) for _ in range(3))
    for key, value in [(api.USER_GROUP_CREATE, create), (USER_GROUP_DIRECTORY, read),
                       (USER_MEMBERSHIP_WRITE, membership)]:
        monkeypatch.setenv(key, value)
    tenant, other = str(ids["tenant"]), str(ids["other"])
    fields = dict(tenant_id=tenant, name="ops", description="Operators", role_id=str(ids["role"]))
    with TestClient(app) as client:
        def post(status, *, token=create, header=tenant, **changes):
            response = client.post("/hypermesh/internal/user/group-create", json={**fields, **changes},
                                   headers={"Authorization": "Bearer " + token, "X-Tenant-ID": header})
            assert response.status_code == status, response.text
            return response

        post(403, token=read)
        post(403, token=membership)
        post(403, header=other)
        post(404, header=other, tenant_id=other)
        post(404, role_id=str(uuid.uuid4()))
        post(422, name="")
        post(422, id=str(uuid.uuid4()))
        created = post(200)
        assert created.headers["cache-control"] == "no-store"
        group = uuid.UUID(created.json()["id"])
        assert created.json() == dict(fields, id=str(group))
        post(409, description="replacement")
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
            assert db.scalar(text("SELECT description FROM groups WHERE id=:id"), {"id": group}) == "Operators"
            db.execute(text("UPDATE tenants SET is_active=false WHERE id=:tenant"), ids)
        post(403, name="inactive")


def test_group_directory(directory_membership, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import group_directory as api
    from hypermesh_service.data_credentials import USER_MEMBERSHIP, USER_MEMBERSHIP_WRITE

    engine, ids = directory_membership
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    directory, read, write = (token_hex(32) for _ in range(3))
    for key, value in [(api.USER_GROUP_DIRECTORY, directory), (USER_MEMBERSHIP, read),
                       (USER_MEMBERSHIP_WRITE, write)]:
        monkeypatch.setenv(key, value)
    tenant, other = str(ids["tenant"]), str(ids["other"])
    group, user = str(ids["group_id"]), str(ids["person"])
    with TestClient(app) as client:
        def lookup(path, status=200, *, scope=tenant, header=tenant, token=directory, **fields):
            headers = {"Authorization": "Bearer " + token, "X-Tenant-ID": header}
            query = {"user_id": user} if path == "user-groups" else {"group_id": group}
            if path == "group-search":
                query = {}
            response = client.post("/hypermesh/internal/user/" + path, headers=headers,
                                   json=dict(query, tenant_id=scope, **fields))
            assert response.status_code == status, response.text
            if status == 200:
                assert response.headers["cache-control"] == "no-store"
            return response.json()

        for path in ("group-members", "user-groups", "group-detail"):
            lookup(path, 403, token=read)
            lookup(path, 403, token=write)
            lookup(path, 403, header=other)
            lookup(path, 404, scope=other, header=other)
        lookup("group-members", 422, limit=501)
        lookup("group-members", 422, offset=-1)
        assert lookup("group-members", limit=1, offset=1) == dict(
            group_id=group, tenant_id=tenant, limit=1, offset=1, total=1, items=[])
        assert lookup("group-members")["items"] == [dict(
            user_id=user, group_id=group, group_name="team", email="member@example.org",
            first_name="A", last_name="B", is_active=True, role_id=None)]
        assert lookup("user-groups") == dict(tenant_id=tenant, user_id=user, items=[
            dict(id=group, name="team", description=None, role_id=str(ids["role"]), tenant_id=tenant)])
        with engine.begin() as db:
            db.execute(text("UPDATE users SET is_active=false WHERE id=:person"), ids)
        assert lookup("group-members")["items"][0]["is_active"] is False
        with engine.begin() as db:
            db.execute(text("UPDATE users SET deleted_at=now() WHERE id=:person"), ids)
        lookup("user-groups", 404)
        assert lookup("group-members")["total"] == 0
        lookup("group-search", 403, token=read)
        lookup("group-search", 403, token=write)
        lookup("group-search", 403, header=other)
        lookup("group-search", 422, limit=501)
        lookup("group-search", 422, q="x" * 257)
        assert lookup("group-search", scope=other, header=other)["total"] == 0
        detail = lookup("group-detail")
        assert detail == dict(id=group, tenant_id=tenant, role_id=str(ids["role"]), name="team", description=None)
        assert lookup("group-search", q=" EaM ", limit=1) == dict(
            tenant_id=tenant, q=" EaM ", items=[detail], total=1, limit=1, offset=0)
        assert lookup("group-search", offset=1) == dict(
            tenant_id=tenant, q=None, items=[], total=1, limit=50, offset=1)
        assert lookup("group-search", q="missing")["total"] == 0
        with engine.begin() as db:
            db.execute(text("UPDATE groups SET description='Volunteer' WHERE id=:group_id"), ids)
        assert lookup("group-search", q="VOL")["items"][0]["id"] == group


def test_organization_directory(directory_membership, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import organization_directory as api, group_directory

    engine, ids = directory_membership
    app = FastAPI()
    app.include_router(api.router)
    app.include_router(group_directory.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    token, group = token_hex(32), token_hex(32)
    monkeypatch.setenv(api.USER_ORG_DIRECTORY, token)
    monkeypatch.setenv(group_directory.USER_GROUP_DIRECTORY, group)
    tenant, other = str(ids["tenant"]), str(ids["other"])
    org = str(uuid.uuid4())
    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
        db.execute(text("""
            INSERT INTO organizations(id,tenant_id,legal_name)
            VALUES (:first,:tenant,'Alpha Ltd'),(:second,:tenant,'Beta Ltd')
        """), dict(first=org, second=uuid.uuid4(), tenant=tenant))
    with TestClient(app) as client:
        def read(path, status=200, *, scope=tenant, header=tenant, key=token, **fields):
            response = client.post("/hypermesh/internal/user/" + path, json=dict(tenant_id=scope, **fields),
                                   headers={"Authorization": "Bearer " + key, "X-Tenant-ID": header})
            assert response.status_code == status, response.text
            if status == 200:
                assert response.headers["cache-control"] == "no-store"
            return response.json()

        path = "member-organizations"
        read(path, 403, key=group, subject="verified")
        read(path, 403, header=other, subject="verified")
        read(path, 422, subject=" ")
        assert read(path, subject="verified", scope=other, header=other)["profile_active"] is False
        assert read(path, subject="verified")["items"] == []
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
            db.execute(text("""
                INSERT INTO identity_org_memberships(tenant_id,organization_id,user_id,role,can_purchase,active)
                SELECT tenant_id,id,:person,'member',false,id=:org FROM organizations WHERE tenant_id=:tenant
            """), dict(ids, org=org))
        page = read(path, subject="verified", q="ALp", limit=1)
        assert page == dict(tenant_id=tenant, subject="verified", q="ALp", offset=0, limit=1,
                            profile_active=True, total=1, items=[dict(id=org, tenant_id=tenant, legal_name="Alpha Ltd")])
        assert read(path, subject="verified", q="Beta")["total"] == 0
        assert read(path, subject="verified", offset=1)["items"] == []
        assert read(path, subject="member@example.org")["profile_active"] is False
        with engine.begin() as db:
            db.execute(text("UPDATE users SET is_active=false WHERE id=:person"), ids)
        absent = read(path, subject="verified")
        assert absent["profile_active"] is False and absent["total"] == 0 and absent["items"] == []

        read("group-search", 403)
        read("organization-search", 403, key=group)
        read("organization-search", 403, header=other)
        read("organization-search", 422, limit=501)
        read("organization-search", 422, q="x" * 257)
        read("organization-detail", 404, scope=other, header=other, organization_id=org)
        assert read("organization-search", scope=other, header=other)["total"] == 0
        detail = read("organization-detail", organization_id=org)
        assert detail == dict(id=org, tenant_id=tenant, legal_name="Alpha Ltd")
        assert read("organization-search", q=" ALp ") == dict(
            tenant_id=tenant, q=" ALp ", limit=50, offset=0, total=1, items=[detail])
        assert read("organization-search", offset=1, limit=1)["items"][0]["legal_name"] == "Beta Ltd"
        assert read("organization-search", offset=2) == dict(
            tenant_id=tenant, q=None, limit=50, offset=2, total=2, items=[])


def test_invoice_entitlement_postgres(owner_schema, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import payment_invoice as api

    engine, _ = owner_schema
    tenant, user = str(uuid.uuid4()), str(uuid.uuid4())
    cases = [
        ("invoice", "stripe_invoice", "succeeded", user, True),
        ("invoice", "stripe_invoice", "succeeded", None, True),
        ("invoice", "stripe_invoice", "refunded", user, False),
        ("invoice", "usage_meter", "succeeded", user, False),
        ("commitment", "stripe_invoice", "succeeded", user, False),
    ]
    ids = [str(uuid.uuid4()) for _ in cases]
    ddl = (Path(schema_startup.__file__).parent / "migrations/0055.sql").read_text()
    with engine.begin() as db:
        db.exec_driver_sql(ddl.split("CREATE TABLE billing_tax_orders")[0])
        db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
        for billing, (scope, kind, status, owner, _) in zip(ids, cases, strict=True):
            db.execute(text("""
                INSERT INTO billing_records (id, tenant_id, scope, actor, user_id, payment_type, currency, status)
                VALUES (:id, :tenant, :scope, 'user', :owner, :kind, 'usd', :status)
            """), dict(id=billing, tenant=tenant, scope=scope, kind=kind, owner=owner, status=status))
    app = FastAPI()
    app.state.hm_persist = SimpleNamespace(engine=engine)
    app.include_router(api.router)
    token = token_hex(32)
    monkeypatch.setenv(api.INVOICE_READ, token)
    path = f"/hypermesh/internal/payments/{tenant}/invoice"
    with TestClient(app) as client:
        assert client.post(path, json={"billing_id": ids[0]}).status_code == 403
        client.headers["Authorization"] = "Bearer " + token
        for billing, (_, _, _, owner, eligible) in zip(ids, cases, strict=True):
            response = client.post(path, json={"billing_id": billing})
            assert response.headers["cache-control"] == "no-store"
            assert response.json() == dict(tenant_id=tenant, billing_id=billing, entitlement=dict(
                eligible=eligible, user_id=owner if eligible else None))
        foreign = str(uuid.uuid4())
        miss = client.post(path.replace(tenant, foreign), json={"billing_id": ids[0]})
        assert miss.json() == dict(tenant_id=foreign, billing_id=ids[0], entitlement=None)
        assert miss.headers["cache-control"] == "no-store"
        missing = str(uuid.uuid4())
        absent = client.post(path, json={"billing_id": missing})
        assert absent.json() == dict(tenant_id=tenant, billing_id=missing, entitlement=None)
        assert absent.headers["cache-control"] == "no-store"

        # A subsequent read of the same invoice must reflect a committed refund.
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
            db.execute(text("UPDATE billing_records SET status='refunded' WHERE tenant_id=:tenant AND id=:billing"),
                       {"tenant": tenant, "billing": ids[0]})
        refunded = client.post(path, json={"billing_id": ids[0]})
        assert refunded.headers["cache-control"] == "no-store"
        assert refunded.json() == dict(tenant_id=tenant, billing_id=ids[0],
                                       entitlement=dict(eligible=False, user_id=None))


@pytest.mark.parametrize("binding", ["allocation", "legacy", "deposit", "checkout", "overlap"])
def test_lease_payment_postgres(owner_schema, monkeypatch, binding):
    import json
    from secrets import token_hex
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import payment_lease as api

    engine, _ = owner_schema
    ddl = (Path(schema_startup.__file__).parent / "migrations/0055.sql").read_text()
    tenant, lease, billing = (str(uuid.uuid4()) for _ in range(3))
    with engine.begin() as db:
        db.exec_driver_sql(ddl.split("CREATE TABLE billing_tax_orders")[0])
        db.exec_driver_sql("CREATE TABLE payment_allocations " + ddl.split(
            "CREATE TABLE payment_allocations ")[1].split("CREATE TABLE payment_settlement_intents")[0])
        db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
        meta = {"actor_sub": "payer", "stripe_tax_recording": {"status": "platform_loss"}, "private": "omit"}
        if binding in ("legacy", "overlap"):
            meta["lease_id"] = lease
        if binding in ("deposit", "overlap"):
            meta["stripe_deposit"] = {"lease_id": lease}
        if binding == "checkout":
            meta["usdc_create_request_id"] = lease
        db.execute(text("""
            INSERT INTO billing_records (id, tenant_id, scope, actor, payment_type, currency, amount, status, metadata)
            VALUES (:id, :tenant, 'lease', 'user', 'fiat_usd', 'usd', 42, 'failed', CAST(:meta AS jsonb))
        """), dict(id=billing, tenant=tenant, meta=json.dumps(meta)))
        if binding in ("allocation", "overlap"):
            db.execute(text("""
                INSERT INTO payment_allocations VALUES (:tenant,:lease,:billing,:host,'wallet','test',0,0,0,0,0,0,false)
            """), dict(tenant=tenant, lease=lease, billing=billing, host=uuid.uuid4()))
    app = FastAPI()
    app.state.hm_persist = SimpleNamespace(engine=engine)
    app.include_router(api.router)
    token = token_hex(32)
    monkeypatch.setenv(api.LEASE_READ, token)
    path = f"/hypermesh/internal/payments/{tenant}/lease"
    with TestClient(app) as client:
        body = {"lease_id": lease}
        assert client.post(path, json=body).status_code == 403
        client.headers["Authorization"] = "Bearer " + token
        foreign = str(uuid.uuid4())
        miss = client.post(path.replace(tenant, foreign), json=body)
        assert miss.json() == dict(tenant_id=foreign, lease_id=lease, payment=None)
        response = client.post(path, json=body)
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == dict(tenant_id=tenant, lease_id=lease, payment=dict(
            billing_record_id=billing, actor_sub="payer", amount_cents=42, currency="usd", status="failed",
            provider_failures=["funding_failed", "tax_failed"], paid_at=None, test_credit_available=False))
        def change_metadata(values):
            with engine.begin() as db:
                db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
                db.execute(text("UPDATE billing_records SET metadata=CAST(:meta AS jsonb) WHERE id=:id"),
                           dict(meta=json.dumps(values), id=billing))

        if binding == "allocation":
            for key in ("lease_id", "usdc_create_request_id"):
                change_metadata({key: foreign})
                assert client.post(path, json=body).status_code == 409
                assert client.post(path, json={"lease_id": foreign}).status_code == 409
        if binding == "checkout":
            for conflict in ({"lease_id": foreign}, {"stripe_deposit": {"lease_id": foreign}}):
                change_metadata(meta | conflict)
                assert client.post(path, json=body).status_code == 409
        change_metadata(meta)
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
            db.execute(text("""
                INSERT INTO billing_records (id, tenant_id, scope, actor, payment_type, currency, status, metadata)
                VALUES (:id, :tenant, 'lease', 'user', 'fiat_usd', 'usd', 'succeeded', CAST(:meta AS jsonb))
            """), dict(id=uuid.uuid4(), tenant=tenant, meta=json.dumps({"stripe_deposit": {"lease_id": lease}})))
        assert client.post(path, json=body).status_code == 409
        assert client.post(path.replace(tenant, foreign), json=body).json() == miss.json()


def test_organization_links(directory_membership, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import organization_links as api
    from hypermesh_service.data_credentials import USER_ORG_DIRECTORY

    engine, ids = directory_membership
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    create, read, write, directory = (token_hex(32) for _ in range(4))
    for name, value in [(api.USER_ORG_CREATE, create), (api.USER_IDP_READ, read),
                        (api.USER_IDP_WRITE, write), (USER_ORG_DIRECTORY, directory)]:
        monkeypatch.setenv(name, value)
    tenant, other = str(ids["tenant"]), str(ids["other"])
    with TestClient(app) as client:
        def post(path, token, status=200, *, scope=tenant, header=None, **fields):
            response = client.post("/hypermesh/internal/user/organization-" + path,
                                   json=dict(tenant_id=scope, **fields),
                                   headers={"Authorization": "Bearer " + token, "X-Tenant-ID": header or scope})
            assert response.status_code == status, response.text
            if status == 200:
                assert response.headers["cache-control"] == "no-store"
            return response.json()

        post("create", directory, 403, legal_name="Acme")
        post("create", create, 403, header=other, legal_name="Acme")
        org = post("create", create, legal_name="Acme")
        assert org["tenant_id"] == tenant and org["legal_name"] == "Acme"
        post("create", create, 409, legal_name="Acme")
        target = dict(organization_id=org["id"])
        key = dict(provider="google", external_key="example.org")
        fields = dict(**target, **key, linked_by_sub="operator")
        post("idp/link", read, 403, **fields)
        post("idp/link", create, 403, **fields)
        post("idp/link", write, 404, scope=other, **fields)
        post("idp/link", write, 422, **dict(fields, external_key="Example.org."))
        post("idp/list", directory, 403, **target)
        post("idp/list", read, 404, scope=other, **target)
        assert post("idp/list", read, **target)["items"] == []
        link = post("idp/link", write, **fields)
        assert link == dict(id=link["id"], tenant_id=tenant, **target, **key)
        second = post("create", create, legal_name="Second")
        post("idp/link", write, 409, **dict(fields, organization_id=second["id"]))
        post("idp/match", read, 404, scope=other, **key)
        assert post("idp/match", read, **key) == link
        assert post("idp/list", read, **target)["items"] == [link]
        remove = dict(**target, link_id=link["id"])
        post("idp/unlink", write, 404, **dict(remove, organization_id=second["id"]))
        post("idp/unlink", read, 403, **remove)
        assert post("idp/unlink", write, **remove) == dict(tenant_id=tenant, **remove)
        post("idp/match", read, 404, **key)
        with engine.begin() as db:
            db.execute(text("UPDATE tenants SET is_active=false WHERE id=:tenant"), ids)
        post("create", create, 403, legal_name="Inactive")


def _check_operator_soft_delete(engine, ids, post, read_token):
    path = "soft-delete"
    post(path, 403, credential=read_token)
    post(path, 403, session="foreign")
    post(path, 404, user_id=str(uuid.uuid4()))
    post(path, 422, reason=" ")
    for lifted in (False, True):
        target = dict(ids, id=uuid.uuid4(), ban=uuid.uuid4(), lifted=lifted)
        user = str(target["id"])
        with engine.begin() as db:
            db.execute(text("""
                INSERT INTO users(id,tenant_id,keycloak_sub,first_name,last_name,email,gender,is_active)
                VALUES (:id,:tenant,:subject,'A','B',:email,'unknown',true)
            """), dict(target, subject=user, email=user + "@example.org"))
            db.execute(text("""
                INSERT INTO operator_bans(id,tenant_id,subject_kind,subject_id,reason,created_by,created_at,lifted_at)
                VALUES (:ban,:tenant,'user',:id,'fixture','fixture',now(),CASE WHEN :lifted THEN now() END)
            """), target)
        post(path, 503, user_id=user, reason="reject")
        with engine.begin() as db:
            assert db.scalar(text("SELECT is_active AND deleted_at IS NULL FROM users WHERE id=:id"), target)
        reply = post(path, 200, user_id=user)
        post(path, 404, user_id=user)
        with engine.begin() as db:
            stamp = db.scalar(text("SELECT deleted_at FROM users WHERE id=:id AND NOT is_active"), target)
            assert reply == dict(tenant_id=str(ids["tenant"]), user_id=user,
                                 banned=not lifted, deleted_at=stamp.isoformat())
            assert db.scalar(text("SELECT lifted_at IS NOT NULL FROM operator_bans WHERE id=:ban"), target) is lifted
            assert db.scalar(text("""
                SELECT count(*) FROM operator_audit WHERE tenant_id=:tenant AND actor='operator'
                AND action='soft_delete' AND target_id=:subject AND reason='support request'
            """), dict(target, subject=user)) == 1


def test_operator_directory_edits(directory_membership, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import operator_directory as api
    from hypermesh_service.data_credentials import USER_MEMBERSHIP_WRITE

    engine, ids = directory_membership
    group_name = "g" * 255
    with engine.begin() as db:
        db.execute(text("UPDATE groups SET name=:name WHERE id=:group_id"), dict(ids, name=group_name))
        db.exec_driver_sql((Path(schema_startup.__file__).parent / "migrations/0064.sql").read_text())
        db.exec_driver_sql("CREATE TABLE service_tenants(tenant_id uuid PRIMARY KEY)")
        db.exec_driver_sql("CREATE TABLE service_outbox(id uuid PRIMARY KEY, tenant_id uuid, envelope jsonb)")
        db.exec_driver_sql("ALTER TABLE operator_audit ADD CHECK (reason <> 'reject')")
        operator = uuid.uuid4()
        db.execute(text("""
            INSERT INTO users(id,tenant_id,keycloak_sub,first_name,last_name,email,gender,is_active)
            VALUES (:id,NULL,'operator','A','B','operator@example.org','unknown',true)
        """), {"id": operator})
        db.exec_driver_sql("INSERT INTO authority_networks VALUES ('one',true)")
        db.execute(text("INSERT INTO authority_tenants VALUES (:tenant,'one')"), ids)
        db.execute(text("INSERT INTO authority_network_admins VALUES ('one',:id,true)"), {"id": operator})
        foreign_role = uuid.uuid4()
        db.execute(text("INSERT INTO roles(id,tenant_id,name) VALUES (:id,:other,'other')"),
                   dict(ids, id=foreign_role))
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    token, ordinary = token_hex(32), token_hex(32)
    monkeypatch.setenv(api.USER_OPERATOR_EDIT, token)
    monkeypatch.setenv(USER_MEMBERSHIP_WRITE, ordinary)
    tenant = str(ids["tenant"])
    user = str(ids["person"])
    sessions = {"valid": {"sub": "operator", "tenant_id": tenant},
                "foreign": {"sub": "operator", "tenant_id": str(ids["other"])},
                "ordinary": {"sub": "verified", "tenant_id": tenant}}
    monkeypatch.setattr("hypermesh_service.operator_ban_api.try_decode_tenant_session_jwt", sessions.get)
    with TestClient(app) as client:
        def post(path, status, *, header=tenant, credential=token, session="valid", **changes):
            fields = dict(tenant_id=tenant, reason="support request")
            if path != "suspend":
                fields["user_id"] = user
            fields.update(changes)
            response = client.post("/hypermesh/internal/user/operator/" + path, json=fields, headers={
                "Authorization": "Bearer " + credential, "X-Tenant-ID": header, "X-Operator-Session": session})
            assert response.status_code == status, response.text
            return response.json()

        role = str(ids["role"])
        post("role", 403, role_id=role, credential=ordinary)
        post("role", 403, role_id=role, header=str(ids["other"]))
        post("role", 422, role_id=role, actor="verified")
        for session in ("", "invalid", "ordinary", "foreign"):
            post("role", 403, role_id=role, session=session)
        post("role", 404, role_id=role, user_id=str(uuid.uuid4()))
        post("role", 409, role_id=str(foreign_role))
        post("role", 503, role_id=role, reason="reject")
        post("membership", 422, group_name=group_name + "x", op="add")
        post("membership", 409, group_name="unknown", op="add")
        post("membership", 503, group_name=group_name, op="remove", reason="reject")
        with engine.begin() as db:
            assert db.scalar(text("SELECT role_id FROM users WHERE id=:person"), ids) is None
            assert db.scalar(text("SELECT count(*) FROM user_group_memberships")) == 1
            assert db.scalar(text("SELECT count(*) FROM service_outbox")) == 0
        assert post("role", 200, role_id=role) == dict(tenant_id=tenant, user_id=user, role_id=role)
        for op in ("remove", "remove", "add", "add"):
            assert post("membership", 200, group_name=group_name, op=op) == dict(
                tenant_id=tenant, user_id=user, group=group_name, op=op)
        with engine.begin() as db:
            assert db.scalar(text("SELECT role_id FROM users WHERE id=:person"), ids) == ids["role"]
            assert db.scalar(text("SELECT count(*) FROM user_group_memberships")) == 1
            assert db.scalar(text("SELECT count(*) FROM service_outbox")) == 2
            audit = db.execute(text("SELECT target_id, detail FROM operator_audit WHERE action='role'")).one()
            assert tuple(audit) == (user, {"role_id": role})
            assert db.scalar(text("SELECT count(*) FROM operator_audit WHERE actor='operator'")) == 5
            db.execute(text("UPDATE operator_audit SET created_at=now()"))
            db.execute(text("""
                INSERT INTO operator_audit(id, tenant_id, actor, action, target_kind, target_id, reason, created_at)
                VALUES (:id, :other, 'foreign', 'role', 'user', 'other', 'foreign', now() + interval '1 day')
            """), dict(ids, id=uuid.uuid4()))
            expected = [str(value) for value in db.scalars(text(
                "SELECT id FROM operator_audit WHERE tenant_id=:tenant ORDER BY id DESC"), ids)]

        read_token = token_hex(32)
        monkeypatch.setenv(api.USER_OPERATOR_AUDIT, read_token)

        def page(status, *, credential=read_token, session="valid", limit=2, offset=0):
            response = client.post("/hypermesh/internal/user/operator/audit",
                                   json=dict(tenant_id=tenant, limit=limit, offset=offset),
                                   headers={"Authorization": "Bearer " + credential, "X-Tenant-ID": tenant,
                                            "X-Operator-Session": session})
            assert response.status_code == status
            if status == 200:
                assert response.headers["cache-control"] == "no-store"
                data = response.json()
                assert data == dict(tenant_id=tenant, limit=limit, offset=offset, items=data["items"])
                assert all(row["tenant_id"] == tenant for row in data["items"])
                return [row["id"] for row in data["items"]]

        page(403, credential=token)
        page(403, session="foreign")
        page(422, limit=201)
        page(422, offset=-1)
        assert page(200) + page(200, offset=2) + page(200, offset=4) == expected
        assert page(200, offset=5) == []

        clear = "model-preference/clear"
        post(clear, 403, credential=read_token)
        post(clear, 403, session="foreign")
        post(clear, 404, user_id=str(uuid.uuid4()))
        post(clear, 422, reason="   ")
        preference = text("SELECT preferences FROM user_preferences WHERE id=:id")
        key = dict(ids, id=uuid.uuid4())
        with engine.begin() as db:
            db.execute(text("""
                INSERT INTO user_preferences(id, tenant_id, user_id, preferences)
                VALUES (:id, :tenant, :person, jsonb_build_object('model_name','old','theme','dark'))
            """), key)
        post(clear, 503, reason="reject")
        with engine.begin() as db:
            assert db.scalar(preference, key) == {"model_name": "old", "theme": "dark"}
        for _ in range(2):
            assert post(clear, 200) == dict(tenant_id=tenant, user_id=user, model_name=None)
        with engine.begin() as db:
            assert db.scalar(preference, key) == {"theme": "dark"}
            assert db.scalar(text("""
                SELECT count(*) FROM operator_audit WHERE tenant_id=:tenant AND actor='operator'
                AND action='clear_model_preference' AND target_id=:target AND reason='support request'
            """), dict(ids, target=user)) == 2
        _check_operator_soft_delete(engine, ids, post, read_token)
        device = dict(subject_kind="device", subject_id="host-1", verb="schedule_hold")
        post("suspend", 403, credential=read_token, **device)
        post("suspend", 403, session="foreign", **device)
        post("suspend", 422, **dict(device, subject_kind="user"))
        post("suspend", 422, **dict(device, verb="refund"))
        post("suspend", 503, reason="reject", **device)
        with engine.begin() as db:
            db.execute(text("""
                INSERT INTO operator_bans(id,tenant_id,subject_kind,subject_id,reason,created_by,created_at)
                VALUES (:id,:other,'device',:person,'fixture','fixture',now())
            """), dict(ids, id=uuid.uuid4()))
        assert post("suspend", 200, **device) == dict(tenant_id=tenant, suspend=device, ban_rows=2)
        with engine.begin() as db:
            assert db.scalar(text("SELECT count(*) FROM operator_bans")) == 3
            audit = db.execute(text("""
                SELECT target_kind, target_id, detail FROM operator_audit
                WHERE tenant_id=:tenant AND action='suspend' AND actor='operator'
            """), ids).one()
            assert tuple(audit) == ("device", "host-1", {"verb": "schedule_hold"})
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE authority_network_admins SET enabled=false")
        post("suspend", 403, **device)
        post(clear, 403)
        post("soft-delete", 403)
        post("membership", 403, group_name=group_name, op="remove")
        page(403)


@pytest.fixture
def journal_record(owner_schema):
    import json

    engine, _ = owner_schema
    tenant, billing = str(uuid.uuid4()), str(uuid.uuid4())
    ddl = (Path(schema_startup.__file__).parent / "migrations/0055.sql").read_text()
    with engine.begin() as db:
        db.exec_driver_sql(ddl.split("CREATE TABLE billing_tax_orders")[0])

    def seed(journal, scope="lease"):
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
            db.execute(text("""
                INSERT INTO billing_records (id, tenant_id, scope, actor, payment_type, currency, status, metadata)
                VALUES (:billing,:tenant,:scope,'user','fiat_usd','usd','succeeded',CAST(:meta AS jsonb))
                ON CONFLICT (id) DO UPDATE SET metadata=EXCLUDED.metadata, scope=EXCLUDED.scope
            """), dict(billing=billing, tenant=tenant, scope=scope,
                       meta=json.dumps(dict(journal, unrelated="omit"))))

    return engine, tenant, billing, seed


def test_refund_journal_postgres(journal_record, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import refund_journal as api
    from hypermesh_service.data_credentials import BANK_JOURNAL

    engine, tenant, billing, seed = journal_record
    app = FastAPI()
    app.state.hm_persist = SimpleNamespace(engine=engine)
    app.include_router(api.router)
    token, reader = token_hex(32), token_hex(32)
    monkeypatch.setenv(api.REFUND_JOURNAL, token)
    monkeypatch.setenv(BANK_JOURNAL, reader)
    path = f"/hypermesh/internal/payments/{tenant}/refund-journal"
    body = {"billing_id": billing}
    scope = dict(tenant_id=tenant, billing_record_id=billing)
    refund = dict(owner_dispatch=dict(scope=scope), refund_cents=42)
    late = dict(scope=scope, status="posting")
    journal = dict(pending_refund=refund, stripe_late_refund=late, stripe_connect_transfer=scope)
    seed(journal)
    with TestClient(app) as client:
        assert client.post(path, json=body).status_code == 403
        client.headers["Authorization"] = "Bearer " + reader
        assert client.post(path, json=body).status_code == 403
        client.headers["Authorization"] = "Bearer " + token
        reply = client.post(path, json=body)
        assert reply.headers["cache-control"] == "no-store"
        assert reply.json() == dict(tenant_id=tenant, billing_id=billing, journal=dict(
            status="succeeded", refund=refund, late_refund=late, transfer=scope))
        foreign = str(uuid.uuid4())
        miss = client.post(path.replace(tenant, foreign), json=body)
        assert miss.json() == dict(tenant_id=foreign, billing_id=billing, journal=None)
        seed(journal, "commitment")
        assert client.post(path, json=body).json()["journal"] is None
        seed({})
        assert client.post(path, json=body).json()["journal"] is None
        for change in (dict(stripe_connect_transfer={}), dict(stripe_late_refund=dict(tenant_id=foreign)),
                       dict(pending_refund=dict(owner_dispatch=dict(scope=dict(scope, billing_record_id=foreign))))):
            seed(journal | change)
            assert client.post(path, json=body).status_code == 409


def test_transfer_journal_postgres(journal_record, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import bank_journal

    engine, tenant, billing, insert = journal_record
    app = FastAPI()
    app.include_router(bank_journal.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    token = token_hex(32)
    bank = token_hex(32)
    monkeypatch.setenv(bank_journal.TRANSFER_JOURNAL, token)
    monkeypatch.setenv(bank_journal.BANK_JOURNAL, bank)
    scope = dict(tenant_id=tenant, billing_record_id=billing)
    transfer = dict(scope, owner_dispatch={"prepared": {"state": scope}, "posts": [{"status": "unknown"}]})
    metadata = dict(stripe_connect_transfer=transfer, pending_refund={"private": True})
    insert(metadata)
    with TestClient(app) as client:
        def read(target=tenant, operation="transfer"):
            return client.post(f"/hypermesh/internal/payments/{target}/{operation}-journal",
                               json={"billing_id": billing})

        role = bank_journal.TRANSFER_JOURNAL
        for value in (None, "", "   ", bank):
            if value is None:
                monkeypatch.delenv(role)
            else:
                monkeypatch.setenv(role, value)
            unavailable = read()
            assert unavailable.status_code == 503
            assert role in unavailable.json()["detail"]
            if value == bank:
                assert bank_journal.BANK_JOURNAL in unavailable.json()["detail"]
            assert bank not in unavailable.text and token not in unavailable.text
        monkeypatch.setenv(role, token)
        assert read().status_code == 403
        client.headers["Authorization"] = "Bearer " + bank
        assert read().status_code == 403
        client.headers["Authorization"] = "Bearer " + token
        assert read(operation="bank").status_code == 403
        response = read()
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == dict(tenant_id=tenant, billing_id=billing, journal=transfer)
        other = str(uuid.uuid4())
        assert read(other).json() == dict(tenant_id=other, billing_id=billing, journal=None)
        insert(metadata, "commitment")
        assert read().json()["journal"] is None
        insert({"pending_refund": {}})
        assert read().json()["journal"] is None
        for bad in ({}, dict(scope, tenant_id=other), dict(scope, billing_record_id=other),
                    dict(scope, owner_dispatch={"prepared": {"state": dict(scope, tenant_id=other)}})):
            insert({"stripe_connect_transfer": bad})
            assert read().status_code == 409


def test_bank_journal_postgres(journal_record, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import bank_journal as api
    from hypermesh_service.data_credentials import HISTORY

    engine, tenant, billing, insert = journal_record

    def seed(journal, scope="lease"):
        insert(dict(stripe_bank_payout=journal), scope)

    app = FastAPI()
    app.state.hm_persist = SimpleNamespace(engine=engine)
    app.include_router(api.router)
    token, reader = token_hex(32), token_hex(32)
    monkeypatch.setenv(api.BANK_JOURNAL, token)
    monkeypatch.setenv(HISTORY, reader)
    path = f"/hypermesh/internal/payments/{tenant}/bank-journal"
    body = {"billing_id": billing}
    plan = dict(tenant_id=tenant, billing_record_id=billing, livemode=False)
    journal = dict(plan=plan, attempts=[dict(outcome="posting"), dict(outcome="not_sent")])
    seed(journal)
    with TestClient(app) as client:
        assert client.post(path, json=body).status_code == 403
        client.headers["Authorization"] = "Bearer " + reader
        assert client.post(path, json=body).status_code == 403
        client.headers["Authorization"] = "Bearer " + token
        reply = client.post(path, json=body)
        assert reply.headers["cache-control"] == "no-store"
        assert reply.json() == dict(tenant_id=tenant, billing_id=billing, journal=journal)
        foreign = str(uuid.uuid4())
        miss = client.post(path.replace(tenant, foreign), json=body)
        assert miss.json() == dict(tenant_id=foreign, billing_id=billing, journal=None)
        seed(journal, "commitment")
        assert client.post(path, json=body).json()["journal"] is None
        for change in (dict(tenant_id=foreign), dict(billing_record_id=foreign), dict(livemode=True)):
            seed(dict(journal, plan=plan | change))
            assert client.post(path, json=body).status_code == 409


def test_obligation_read_postgres(owner_schema, monkeypatch):
    import json
    from sqlalchemy.exc import IntegrityError
    from secrets import token_hex
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import obligation_read as api

    engine, _ = owner_schema
    tenant, lease, host, billing = (str(uuid.uuid4()) for _ in range(4))
    ddl = (Path(schema_startup.__file__).parent / "migrations/0055.sql").read_text()
    with engine.begin() as db:
        db.exec_driver_sql(ddl.split("CREATE TABLE billing_tax_orders")[0])
        db.exec_driver_sql(ddl[ddl.index("CREATE TABLE payment_obligation_handoffs"):
                               ddl.index("CREATE TABLE payment_settlement_intents")])
        db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
        params = dict(tenant=tenant, lease=lease, host=host, billing=billing, event=uuid.uuid4())
        transfer = dict(transfer_id="private", amount_cents=90, reversed_cents=5)
        db.execute(text("""
            INSERT INTO billing_records (id, tenant_id, scope, actor, payment_type, currency, status, metadata)
            VALUES (:billing,:tenant,'lease','user','fiat_usd','usd','succeeded',CAST(:meta AS jsonb))
        """), dict(params, meta=json.dumps({"stripe_connect_transfer": transfer})))
        db.execute(text("""
            INSERT INTO payment_allocations VALUES
            (:tenant,:lease,:billing,:host,'wallet','p1_hardware',100,0,10,1000,90,900000,false)
        """), params)
        db.execute(text("""
            INSERT INTO payment_obligations VALUES
            (:tenant,:lease,:billing,:host,'wallet','p1_hardware',100,1000,90,900000,:event,now())
        """), params)
        db.exec_driver_sql((Path(schema_startup.__file__).parent / "migrations/0080.sql").read_text())
    app = FastAPI()
    app.state.hm_persist = SimpleNamespace(engine=engine)
    app.include_router(api.router)
    token = token_hex(32)
    monkeypatch.setenv(api.OBLIGATIONS_READ, token)
    path = f"/hypermesh/internal/payments/{tenant}/obligations"
    with TestClient(app) as client:
        assert client.post(path, json={}).status_code == 403
        client.headers["Authorization"] = "Bearer " + token
        foreign = str(uuid.uuid4())
        assert client.post(path.replace(tenant, foreign), json={}).json() == dict(tenant_id=foreign, items=[])
        reply = client.post(path, json={})
        assert reply.headers["cache-control"] == "no-store"
        assert reply.json() == dict(tenant_id=tenant, items=[dict(
            tenant_id=tenant, lease_id=lease, host_org_id=host, kind="p1_hardware", host_pubkey="wallet",
            gross_cents=100, processing_fee_cents=0, platform_take_cents=10, take_bps=1000,
            net_cents=90, net_usdc_atoms=900000, refunded=False, host_paid=True)])
        def rails():
            return client.post(path, json={"include_payout_rail": True})

        def filtered(rail, target=tenant):
            return client.post(path.replace(tenant, target), json={"include_payout_rail": True, "payout_rail": rail})

        assert filtered("wire").status_code == 422
        assert filtered("usdc", foreign).json() == dict(tenant_id=foreign, payout_rail="usdc", items=[])
        assert filtered("usd").json() == dict(tenant_id=tenant, payout_rail="usd", items=[])
        assert filtered("usdc").json() == dict(rails().json(), payout_rail="usdc")
        assert rails().json()["items"][0]["payout_rail"] == "usdc"
        assert client.post(path, json={"include_payout_rail": "yes"}).status_code == 422
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
            with pytest.raises(IntegrityError), db.begin_nested():
                db.execute(text("UPDATE payment_obligations SET payout_rail='usd'"))
            with pytest.raises(IntegrityError), db.begin_nested():
                db.execute(text("UPDATE payment_allocations SET host_wallet=NULL"))
            db.execute(text("UPDATE payment_allocations SET payout_rail='usd', host_wallet=NULL, net_usdc_atoms=NULL"))
        assert rails().status_code == 409
        for method in ("usd", "usdc"):
            assert filtered(method).status_code == 409
            assert filtered(method, foreign).json()["items"] == []
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
            db.execute(text("UPDATE payment_obligations SET payout_rail='usd', host_wallet=NULL, net_usdc_atoms=NULL"))
        usd, = rails().json()["items"]
        assert filtered("usd").json() == dict(tenant_id=tenant, payout_rail="usd", items=[usd])
        assert filtered("usdc").json() == dict(tenant_id=tenant, payout_rail="usdc", items=[])
        assert usd == dict(reply.json()["items"][0], payout_rail="usd", host_pubkey=None, net_usdc_atoms=None)
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
            db.execute(text("UPDATE payment_allocations SET refunded=true"))
            db.execute(text("UPDATE payment_obligations SET net_cents=0"))
            db.execute(text("UPDATE billing_records SET status='refunded', amount=0"))
        assert rails().status_code == 409
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
            db.execute(text("""
                INSERT INTO payment_allocation_refunds
                (tenant_id, lease_id, billing_record_id, operation_id, payout_rail, original_net_usdc_atoms)
                VALUES (:tenant,:lease,:billing,:event,'usd',NULL)
            """), params)
        assert rails().json()["items"] == [dict(usd, refunded=True, net_cents=0)]
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
            db.execute(text("UPDATE payment_allocation_refunds SET payout_rail='usdc', original_net_usdc_atoms=900000"))
        for method in ("usd", "usdc"):
            assert filtered(method).status_code == 409
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
            db.execute(text("UPDATE payment_allocation_refunds SET payout_rail='usd', original_net_usdc_atoms=NULL"))
        other = str(uuid.uuid4())
        for conflict in ({"lease_id": other}, {"usdc_create_request_id": other},
                         {"stripe_deposit": {"lease_id": other}}):
            with engine.begin() as db:
                db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
                db.execute(text("UPDATE billing_records SET metadata=CAST(:meta AS jsonb)"),
                           {"meta": json.dumps(conflict)})
            assert client.post(path, json={}).status_code == 409
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
            db.execute(text("UPDATE billing_records SET metadata='{}'::jsonb"))
            db.execute(text("UPDATE payment_obligations SET gross_cents=101"))
        assert client.post(path, json={}).status_code == 409
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
            db.execute(text("UPDATE payment_obligations SET gross_cents=100"))
            db.execute(text("UPDATE payment_allocations SET host_org_id=:other"), {"other": uuid.uuid4()})
        assert client.post(path, json={}).status_code == 409


@pytest.fixture
def operator_tenant(directory_membership):
    engine, ids = directory_membership
    with engine.begin() as db:
        db.exec_driver_sql((Path(schema_startup.__file__).parent / "migrations/0064.sql").read_text())
        operator = uuid.uuid4()
        db.execute(text("""
            INSERT INTO users(id,tenant_id,keycloak_sub,first_name,last_name,email,gender,is_active)
            VALUES (:id,NULL,'operator','A','B','operator@example.org','unknown',true)
        """), {"id": operator})
        db.exec_driver_sql("INSERT INTO authority_networks VALUES ('one',true)")
        db.execute(text("INSERT INTO authority_tenants VALUES (:tenant,'one')"), ids)
        db.execute(text("INSERT INTO authority_network_admins VALUES ('one',:id,true)"), {"id": operator})
    return engine, ids


def test_operator_history(operator_tenant, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import operator_ban_api as api

    engine, ids = operator_tenant
    tenant = str(ids["tenant"])
    with engine.begin() as db:
        db.execute(text("""
            INSERT INTO operator_bans(id,tenant_id,subject_kind,subject_id,reason,created_by,created_at,lifted_at)
            VALUES (:id,:tenant,'device',:subject,'history','operator',now(),:lifted)
        """), [dict(id=uuid.UUID(int=i), tenant=ids["tenant" if i <= 101 else "other"],
                    subject=uuid.uuid4(), lifted=None) for i in range(1, 103)])
        db.execute(text("UPDATE operator_bans SET lifted_at=now() WHERE id=:id"), {"id": uuid.UUID(int=1)})
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    token, write = token_hex(32), token_hex(32)
    monkeypatch.setenv(api.BAN_HISTORY, token)
    monkeypatch.setenv(api.BAN_WRITE, write)
    monkeypatch.setattr(api, "try_decode_tenant_session_jwt",
                        {"valid": {"sub": "operator", "tenant_id": tenant}}.get)
    with TestClient(app) as client:
        def read(status=200, *, key=token, session="valid", **fields):
            response = client.post("/hypermesh/internal/user/bans/history", json=dict(tenant_id=tenant, **fields),
                                   headers={"Authorization": "Bearer " + key, "X-Tenant-ID": tenant,
                                            "X-Operator-Session": session})
            assert response.status_code == status
            if status == 200:
                assert response.headers["cache-control"] == "no-store"
                return response.json()

        read(403, key=write)
        read(403, session="invalid")
        first = read()
        assert first["more"] and len(first["items"]) == 100
        assert first["items"][0]["lifted_at"]
        last = first["items"][-1]
        assert read(subject_kind="user")["items"] == []
        assert read(subject_id=last["subject_id"])["items"] == [last]
        cursor = dict(id=last["id"], created_at=last["created_at"])
        second = read(after=cursor)
        assert not second["more"]
        assert [item["id"] for item in second["items"]] == [str(uuid.UUID(int=101))]
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE authority_network_admins SET enabled=false")
        read(403, after=cursor)


def test_operator_user_search(operator_tenant, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import operator_directory as api

    engine, ids = operator_tenant
    tenant = str(ids["tenant"])
    with engine.begin() as db:
        db.execute(text("""
            INSERT INTO users(id,tenant_id,first_name,last_name,email,gender,is_active,deleted_at)
            VALUES (:id,:tenant,'Other','Profile',:email,'unknown',false,:deleted)
        """), [dict(id=uuid.uuid4(), tenant=ids[key], email=email, deleted=None)
               for key, email in (("tenant", "z@example.org"), ("other", "b@example.org"))])
        db.execute(text("""
            INSERT INTO operator_bans(id,tenant_id,subject_kind,subject_id,reason,created_by,created_at)
            VALUES (:id,:tenant,:kind,:person,'review','operator',now())
        """), [dict(id=uuid.uuid4(), tenant=ids[key], kind=kind, person=ids["person"])
               for key, kind in (("tenant", "user"), ("other", "user"), ("tenant", "group"))])
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    read, edit = token_hex(32), token_hex(32)
    monkeypatch.setenv(api.USER_OPERATOR_DIRECTORY, read)
    monkeypatch.setenv(api.USER_OPERATOR_EDIT, edit)
    monkeypatch.setattr("hypermesh_service.operator_ban_api.try_decode_tenant_session_jwt",
                        {"valid": {"sub": "operator", "tenant_id": tenant}}.get)
    with TestClient(app) as client:
        def search(status=200, *, token=read, session="valid", q=None, offset=0, limit=1):
            response = client.post("/hypermesh/internal/user/operator/users",
                                   json=dict(tenant_id=tenant, limit=limit, offset=offset, q=q),
                                   headers={"Authorization": "Bearer " + token, "X-Tenant-ID": tenant,
                                            "X-Operator-Session": session})
            assert response.status_code == status
            if status == 200:
                assert response.headers["cache-control"] == "no-store"
                return response.json()

        search(403, token=edit)
        search(403, session="invalid")
        search(422, limit=201)
        first = search()
        assert first["total"] == 2
        member, = first["items"]
        assert member["id"] == str(ids["person"])
        assert member["active_ban"]["tenant_id"] == tenant
        assert member["active_ban"]["subject_kind"] == "user"
        assert "password" not in member and "keycloak_sub" not in member
        assert search(q=" MEMBER@ ")["items"] == [member]
        assert search(q="profile")["items"] == search(offset=1)["items"]
        assert search(offset=2) == dict(items=[], total=2, limit=1, offset=2, q=None, tenant_id=tenant)
        with engine.begin() as db:
            db.execute(text("UPDATE operator_bans SET lifted_at=now() WHERE tenant_id=:tenant AND subject_kind='user'"), ids)
            db.execute(text("UPDATE users SET deleted_at=now() WHERE email='z@example.org'"))
        page = search()
        assert page["total"] == 1 and page["items"][0]["active_ban"] is None
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE authority_network_admins SET enabled=false")
        search(403)


def test_operator_organization_search(operator_tenant, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import operator_directory as api
    from hypermesh_service.data_credentials import USER_ORG_DIRECTORY

    engine, ids = operator_tenant
    tenant = str(ids["tenant"])
    org = uuid.uuid4()
    with engine.begin() as db:
        db.execute(text("""
            INSERT INTO organizations(id,tenant_id,legal_name)
            VALUES (:org,:tenant,'North Lab'), (:second,:tenant,'South Lab'), (:foreign,:other,'North Lab')
        """), dict(ids, org=org, second=uuid.uuid4(), foreign=uuid.uuid4()))
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    token, ordinary = token_hex(32), token_hex(32)
    monkeypatch.setenv(api.USER_OPERATOR_DIRECTORY, token)
    monkeypatch.setenv(USER_ORG_DIRECTORY, ordinary)
    monkeypatch.setattr("hypermesh_service.operator_ban_api.try_decode_tenant_session_jwt",
                        {"valid": dict(sub="operator", tenant_id=tenant),
                         "foreign": dict(sub="operator", tenant_id=str(ids["other"]))}.get)
    with TestClient(app) as client:
        def search(status=200, *, credential=token, session="valid", q=" NORTH "):
            response = client.post("/hypermesh/internal/user/operator/organizations",
                                   json=dict(tenant_id=tenant, q=q, limit=100, offset=0),
                                   headers={"Authorization": "Bearer " + credential, "X-Tenant-ID": tenant,
                                            "X-Operator-Session": session})
            assert response.status_code == status
            if status == 200:
                assert response.headers["cache-control"] == "no-store"
                return response.json()

        search(403, credential=ordinary)
        search(403, session="foreign")
        search(403, session="invalid")
        search(422, q="x" * 257)
        assert search() == dict(tenant_id=tenant, q=" NORTH ", limit=100, offset=0, total=1,
                                items=[dict(tenant_id=tenant, id=str(org), legal_name="North Lab")])
        assert search(q=None)["total"] == 2
        with engine.begin() as db:
            db.execute(text("""
                INSERT INTO operator_bans(id,tenant_id,subject_kind,subject_id,reason,created_by,created_at)
                SELECT :id,:tenant,'user',id,'review','admin',now() FROM users
                WHERE tenant_id IS NULL AND keycloak_sub='operator'
            """), dict(ids, id=uuid.uuid4()))
        search(403)
        with engine.begin() as db:
            db.execute(text("UPDATE operator_bans SET lifted_at=now() WHERE tenant_id=:tenant"), ids)
        assert search()["total"] == 1
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE authority_network_admins SET enabled=false")
        search(403)


def test_squad_browser_authority(owner_schema, monkeypatch):
    from hypermesh_service.squad_browser import TEST_TENANT, _test_member_query

    from hypermesh_service.squad_owner_fixture import fixture_identity, reconcile

    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    engine, _ = owner_schema
    email = f"sea-first-forum-{uuid.uuid4().hex}@test.hyperme.sh"
    subject = str(uuid.uuid4())
    args = dict(fixture_identity(subject, email),
                role=uuid.uuid4(), grp=uuid.uuid4(), membership=uuid.uuid4())
    with engine.begin() as db:
        db.exec_driver_sql((Path(schema_startup.__file__).parent / "migrations/0053.sql").read_text())
        db.execute(text("SELECT set_config('app.current_tenant_id', :tid, true)"), {"tid": str(TEST_TENANT)})
        db.execute(text("INSERT INTO tenants(id,name,is_active) VALUES (:tenant,'s3r.ch TEST',true)"), args)
        query = _test_member_query(TEST_TENANT, args["subject"])
        assert db.scalar(*query) is None
        reconcile(db, subject, email, False)
        assert db.scalar(*query) == args["person"]
        reconcile(db, str(uuid.uuid4()), email, True)
        assert db.scalar(*query) == args["person"]
        db.execute(text("INSERT INTO roles(id,tenant_id,name) VALUES (:role,:tenant,'member')"), args)
        db.execute(text("INSERT INTO groups(id,tenant_id,name,role_id) VALUES (:grp,:tenant,'team',:role)"), args)
        db.execute(text("INSERT INTO user_group_memberships(id,tenant_id,user_id,group_id) "
                        "VALUES (:membership,:tenant,:person,:grp)"), args)
        assert db.scalar(*query) == args["person"]
        for kind, target in [('user', args['person']), ('user', uuid.UUID(args['subject'])), ('group', args['grp'])]:
            db.execute(text("""
                INSERT INTO operator_bans(id,tenant_id,subject_kind,subject_id,reason,created_by,created_at)
                VALUES (:id,:tenant,:kind,:target,'test','operator',now())
            """), dict(args, id=uuid.uuid4(), kind=kind, target=target))
            assert db.scalar(*query) is None
            db.execute(text("UPDATE operator_bans SET lifted_at=now() WHERE lifted_at IS NULL"))
            assert db.scalar(*query) == args["person"]
        for statement in [
            "INSERT INTO identity_retirements(subject,retired_at) VALUES (:subject,now())",
            """INSERT INTO account_lifecycles(subject,requested_at,requested_by,source,state,
                       financial_hold,retry_at,effects)
               VALUES (:subject,now(),:subject,'self','closing',false,now(),'{}')""",
        ]:
            savepoint = db.begin_nested()
            db.execute(text(statement), args)
            assert db.scalar(*query) is None
            savepoint.rollback()
            assert db.scalar(*query) == args["person"]
        db.execute(text("UPDATE users SET is_active=false WHERE id=:person"), args)
        assert db.scalar(*query) is None
        db.execute(text("UPDATE users SET is_active=true WHERE id=:person"), args)
        assert db.scalar(*query) == args["person"]
        reconcile(db, subject, email, True)
        reconcile(db, subject, email, True)
        assert db.scalar(*query) is None


def test_operator_reset_recipient(operator_tenant, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import operator_directory as api

    engine, ids = operator_tenant
    tenant, user = str(ids["tenant"]), str(ids["person"])
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    read, write = token_hex(32), token_hex(32)
    monkeypatch.setenv(api.USER_OPERATOR_DIRECTORY, read)
    monkeypatch.setenv(api.USER_OPERATOR_EDIT, write)
    sessions = {"valid": dict(sub="operator", tenant_id=tenant),
                "foreign": dict(sub="operator", tenant_id=str(ids["other"]))}
    monkeypatch.setattr("hypermesh_service.operator_ban_api.try_decode_tenant_session_jwt", sessions.get)
    with TestClient(app) as client:
        def post(path, status, credential, session="valid", **fields):
            response = client.post("/hypermesh/internal/user/operator/" + path,
                                   json=dict(tenant_id=tenant, user_id=user, **fields),
                                   headers={"Authorization": "Bearer " + credential, "X-Tenant-ID": tenant,
                                            "X-Operator-Session": session})
            assert response.status_code == status, response.text
            return response.json()

        lookup, audit = "reset-recipient", "reset-mail-audit"
        email = "MEMBER@example.org"
        post(lookup, 403, write, email=email)
        post(lookup, 403, read, session="foreign", email=email)
        post(lookup, 409, read, email="other@example.org")
        assert post(lookup, 200, read, email=email) == dict(tenant_id=tenant, user_id=user, email=email.lower())
        post(audit, 403, read, reason="support")
        post(audit, 422, write, reason=" ")
        assert post(audit, 200, write, reason="support") == dict(tenant_id=tenant, user_id=user, recorded=True)
        with engine.begin() as db:
            row = db.execute(text("""
                SELECT actor, action, target_id, reason, detail FROM operator_audit WHERE tenant_id=:tenant
            """), ids).one()
            assert tuple(row) == ("operator", "mail", user, "support", {"kind": "password_reset", "provider": "keycloak"})
            db.exec_driver_sql("UPDATE authority_network_admins SET enabled=false")
        post(audit, 403, write, reason="support")
        post(lookup, 403, read, email=email)
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE authority_network_admins SET enabled=true")
        for change, status in (("is_active=false", 409), ("is_active=true, keycloak_sub=NULL", 409),
                               ("deleted_at=now()", 404), ("deleted_at=NULL, tenant_id=NULL", 404)):
            with engine.begin() as db:
                db.execute(text(f"UPDATE users SET {change} WHERE id=:person"), ids)
            post(lookup, status, read, email=email)


def test_operator_console_authority(operator_tenant, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import operator_directory as api

    engine, ids = operator_tenant
    tenant = str(ids["tenant"])
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    token, other = token_hex(32), token_hex(32)
    monkeypatch.setenv(api.USER_OPERATOR_DIRECTORY, token)
    monkeypatch.setenv(api.USER_OPERATOR_EDIT, other)
    sessions = {"valid": dict(sub="operator", tenant_id=tenant),
                "member": dict(sub="verified", tenant_id=tenant),
                "foreign": dict(sub="operator", tenant_id=str(ids["other"]))}
    monkeypatch.setattr("hypermesh_service.operator_ban_api.try_decode_tenant_session_jwt", sessions.get)
    with TestClient(app) as client:
        def check(status, *, credential=token, session="valid", **fields):
            response = client.post("/hypermesh/internal/user/operator/authority",
                                   json=dict(tenant_id=tenant, **fields),
                                   headers={"Authorization": "Bearer " + credential, "X-Tenant-ID": tenant,
                                            "X-Operator-Session": session})
            assert response.status_code == status
            if status == 200:
                assert response.headers["cache-control"] == "no-store"
                assert response.json() == dict(tenant_id=tenant, subject="operator")

        check(403, credential=other)
        check(422, subject="operator")
        for session in ("invalid", "foreign", "member"):
            check(403, session=session)
        check(200)
        with engine.begin() as db:
            db.execute(text("""
                INSERT INTO operator_bans(id,tenant_id,subject_kind,subject_id,reason,created_by,created_at)
                SELECT :id,:tenant,'user',id,'review','admin',now() FROM users
                WHERE tenant_id IS NULL AND keycloak_sub='operator'
            """), dict(ids, id=uuid.uuid4()))
        check(403)
        with engine.begin() as db:
            db.execute(text("UPDATE operator_bans SET lifted_at=now() WHERE tenant_id=:tenant"), ids)
        check(200)
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE authority_network_admins SET enabled=false")
        check(403)


def test_operator_peers(operator_tenant, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import operator_peers as api

    engine, ids = operator_tenant
    tenant = str(ids["tenant"])
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    read, write = token_hex(32), token_hex(32)
    monkeypatch.setenv(api.USER_PEER_READ, read)
    monkeypatch.setenv(api.USER_PEER_WRITE, write)
    monkeypatch.setattr("hypermesh_service.operator_ban_api.try_decode_tenant_session_jwt",
                        {"valid": dict(sub="operator", tenant_id=tenant)}.get)
    with engine.begin() as db:
        db.exec_driver_sql("ALTER TABLE operator_audit ADD CHECK (reason <> 'reject')")
        db.execute(text("""
            INSERT INTO operator_peers(id,tenant_id,display_name,base_url,peer_tenant_id,
                                       last_health_ok,last_health_detail,checked_at)
            VALUES (:id,:other,'foreign','https://foreign.invalid','external',false,'down',now())
        """), dict(ids, id=uuid.uuid4()))
    with TestClient(app) as client:
        def post(path, token, status=200, *, session="valid", **fields):
            reply = client.post("/hypermesh/internal/user/operator/peers/" + path,
                                json=dict(tenant_id=tenant, **fields),
                                headers={"Authorization": "Bearer " + token, "X-Tenant-ID": tenant,
                                         "X-Operator-Session": session})
            assert reply.status_code == status
            if status == 200:
                assert reply.headers["cache-control"] == "no-store"
                return reply.json()

        peer = dict(display_name="Lab", base_url="https://peer.invalid", peer_tenant_id="external",
                    last_health_ok=False, last_health_detail="offline")
        post("save", read, 403, **peer)
        post("list", write, 403)
        post("save", write, 403, session="invalid", **peer)
        post("save", write, 503, **dict(peer, display_name="reject"))
        assert post("list", read)["items"] == []
        saved = post("save", write, **peer)
        assert post("list", read) == dict(tenant_id=tenant, items=[saved], more=False)
        assert post("list", read, after=dict(id=saved["id"], checked_at=saved["checked_at"]))["items"] == []
        with engine.begin() as db:
            audit = db.execute(text("SELECT actor,target_id,detail FROM operator_audit WHERE action='peer_save'")).one()
            assert tuple(audit) == ("operator", saved["id"], {"health": "down"})
            db.exec_driver_sql("UPDATE authority_network_admins SET enabled=false")
        post("list", read, 403)
        post("save", write, 403, **peer)


def test_capture_journal_postgres(journal_record, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import capture_journal as api
    from hypermesh_service.data_credentials import TRANSFER_JOURNAL

    engine, tenant, billing, seed = journal_record
    ddl = (Path(schema_startup.__file__).parent / "migrations/0055.sql").read_text()
    with engine.begin() as db:
        for table, following in (("billing_tax_orders", "connect_control_proofs"),
                                 ("billing_tax_calculations", "connect_access_states")):
            start = ddl.index("CREATE TABLE " + table)
            db.exec_driver_sql(ddl[start:ddl.index("CREATE TABLE " + following, start)])
    token = token_hex(32)
    monkeypatch.delenv(api.CAPTURE_JOURNAL, raising=False)
    monkeypatch.setenv(TRANSFER_JOURNAL, token)
    app = FastAPI()
    app.state.hm_persist = SimpleNamespace(engine=engine)
    app.include_router(api.router)
    binding = dict(tenant_id=tenant, billing_record_id=billing, tax_payable=None, intent_id="pi_test")
    meta = dict(stripe_deposit=binding, payment_rail="stripe_stablecoin")
    with TestClient(app) as client:
        def read(target=tenant):
            return client.post(f"/hypermesh/internal/payments/{target}/capture-journal",
                               json={"billing_id": billing})

        assert api.CAPTURE_JOURNAL in read().json()["detail"]
        monkeypatch.setenv(api.CAPTURE_JOURNAL, token_hex(32))
        assert read().status_code == 403
        client.headers["Authorization"] = "Bearer " + token
        assert read().status_code == 403
        monkeypatch.delenv(TRANSFER_JOURNAL)
        monkeypatch.setenv(api.CAPTURE_JOURNAL, token)
        seed(meta, "commitment")
        assert read().json()["journal"] is None
        seed({"stripe_deposit": dict(binding, billing_record_id=str(uuid.uuid4()))})
        assert read().status_code == 409
        seed(dict(meta, stripe_payment_intent_id="pi_other"))
        assert read().status_code == 409
        seed(dict(meta, stripe_payment_intent_id="pi_test"))
        assert read(str(uuid.uuid4())).json()["journal"] is None
        response = read()
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["journal"] == dict(
            status="succeeded", currency="usd", metadata=meta, processor_reference="pi_test")
        meta["stripe_payment_intent_id"] = "pi_test"
        revision = str(uuid.uuid4())
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
            db.execute(text("""
                INSERT INTO billing_tax_orders (revision_id,tenant_id,billing_record_id,seller_id,
                    supply,fee_payer,policy_version,tax_code,subtotal_cents,country,state,postal_code,city,line1,line2)
                VALUES (:revision,:tenant,:billing,:tenant,'owned','host','EXAMPLE-v1','txcd_12345678',
                        100,'US','WA','98101','Seattle','private','')
            """), dict(revision=revision, tenant=tenant, billing=billing))
        assert read().status_code == 409
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
            db.execute(text("""
                INSERT INTO billing_tax_calculations (revision_id,tenant_id,attempted_at,status,
                    provider_id,tax_cents,total_cents,expires_at,breakdown)
                VALUES (:revision,:tenant,to_timestamp(1),'bound','taxcalc_test',7,107,to_timestamp(60),'[{}]')
            """), dict(revision=revision, tenant=tenant))
        assert read().status_code == 409
        payable = dict(version=1, revision_id=revision, calculation_id="taxcalc_test", subtotal_cents=100,
                       tax_cents=7, total_cents=107, expires_at=60, policy_version="EXAMPLE-v1", tax_code="txcd_12345678")
        binding["tax_payable"] = payable
        seed(dict(meta, stripe_tax_payable=payable))
        result = read()
        assert result.status_code == 200 and "private" not in result.text
        assert result.json()["journal"]["metadata"]["stripe_tax_payable"] == payable


@pytest.mark.parametrize("change", [
    "UPDATE authority_networks SET enabled=false WHERE id='hyperme.sh'",
    "UPDATE authority_tenants SET network_id='one' WHERE network_id='hyperme.sh'",
])
def test_marketplace_network_preserves_conflicts(operator_tenant, change):
    from hypermesh_service import marketplace_fixture as fixture

    engine, _ = operator_tenant
    fixture.reconcile(engine, prepare_network=True)
    with engine.begin() as db:
        assert db.exec_driver_sql(change).rowcount == 1
    with pytest.raises(ValueError, match="marketplace network"):
        fixture.reconcile(engine, prepare_network=True)


def test_host_tenant_status(operator_tenant, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import private_data as api

    engine, ids = operator_tenant
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    token, bans = token_hex(32), token_hex(32)
    monkeypatch.setenv(api.HOST_TENANT, token)
    monkeypatch.setenv(api.BANS, bans)
    with TestClient(app) as client:
        def check(expected, *, tenant=ids["tenant"], scoped=True, credential=token, header=None, status=200):
            query = dict(tenant_id=str(tenant), request_id=str(uuid.uuid4()), scoped=scoped)
            response = client.post("/hypermesh/internal/user/host-tenant", json=query, headers={
                "Authorization": "Bearer " + credential, "X-Tenant-ID": str(header or tenant)})
            assert response.status_code == status, response.text
            if status == 200:
                assert response.headers["cache-control"] == "no-store"
                assert response.json() == dict(query, active=expected)
                assert response.json()["active"] is expected

        check(None, credential=bans, status=403)
        check(None, header=ids["other"], status=403)
        check(None, scoped=1, status=422)
        from hypermesh_service import marketplace_fixture

        marketplace_fixture.reconcile(engine, prepare_network=True)
        marketplace_fixture.reconcile(engine, prepare_network=True)
        check(True, tenant=marketplace_fixture.TENANT)
        check(True)
        check(False, tenant=ids["other"])
        check(True, tenant=ids["other"], scoped=False)
        missing = uuid.uuid4()
        check(False, tenant=missing)
        check(None, tenant=missing, scoped=False)
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE authority_networks SET enabled=false")
        check(False)
        check(True, scoped=False)
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE authority_networks SET enabled=true")
            db.execute(text("UPDATE tenants SET is_active=false WHERE id=:tenant"), ids)
        check(False)
        check(False, scoped=False)


def test_payment_payouts_postgres(journal_record, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import payment_payouts as api
    from hypermesh_service.data_credentials import TRANSFER_JOURNAL

    engine, tenant, billing, seed = journal_record
    org = str(uuid.uuid4())
    transfer = dict(host_org_id=org, tenant_id=tenant, billing_record_id=billing, lease_id=str(uuid.uuid4()),
                    account_id="private", owner_dispatch={"secret": True}, status="pending", attempts=2)
    seed(dict(stripe_connect_transfer=transfer))
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    token = token_hex(32)
    monkeypatch.setenv(api.PAYOUTS, token)
    monkeypatch.setenv(TRANSFER_JOURNAL, token_hex(32))
    with TestClient(app) as client:
        def page(target=tenant, **changes):
            return client.post(f"/hypermesh/internal/payments/{target}/payouts",
                               json={"host_org_id": org, **changes})

        assert page().status_code == 403
        client.headers["Authorization"] = "Bearer " + token
        assert page(limit=501).status_code == 422
        assert page(offset=-1).status_code == 422
        assert page(str(uuid.uuid4())).json()["items"] == []
        assert page(host_org_id=str(uuid.uuid4())).json()["items"] == []
        assert page(offset=1).json()["items"] == []
        reply = page(limit=1)
        assert reply.headers["cache-control"] == "no-store"
        assert reply.json()["host_org_id"] == org
        item, = reply.json()["items"]
        assert item["billing_record_id"] == billing and item["attempts"] == 2
        assert "private" not in reply.text and "owner_dispatch" not in reply.text
        seed(dict(stripe_connect_transfer=dict(transfer, tenant_id=str(uuid.uuid4()))))
        assert page().status_code == 409
        for key in ("tenant_id", "billing_record_id"):
            state = {"tenant_id": tenant, "billing_record_id": billing, key: str(uuid.uuid4())}
            dispatch = {"prepared": {"state": state}}
            seed(dict(stripe_connect_transfer=dict(transfer, owner_dispatch=dispatch)))
            assert page().status_code == 409
        monkeypatch.setenv(TRANSFER_JOURNAL, token)
        assert page().status_code == 503


def test_begin_card_attempt_postgres(journal_record):
    from fastapi import HTTPException
    from hypermesh_service.payment_card_attempt import begin_attempt, capture_allowed, record_cancellation, record_capture_mode
    from sqlalchemy.exc import IntegrityError
    from hypermesh_service.payment_card_intent import bind_intent, freeze_tax

    engine, tenant, billing, seed = journal_record
    meta = dict(organization_id=str(uuid.uuid4()), lease_id=str(uuid.uuid4()), actor_sub="payer")
    seed(meta)
    user = str(uuid.uuid4())
    context = dict(meta, user_id=user, tenant_id=tenant, billing_record_id=billing, payment_rail="fiat_usd")
    params = dict(context=context, subtotal=100, address={"country": "US"}, product="product",
                  livemode=False, platform=None, deadline=4102444800, transfers=False,
                  fee_settings={"include_tax_fee": True})
    migrations = Path(schema_startup.__file__).parent / "migrations"
    with engine.begin() as db:
        for name in ("0079.sql", "0089.sql"):
            db.exec_driver_sql((migrations / name).read_text())
        db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
        db.execute(text("UPDATE billing_records SET status='pending',user_id=:user,amount=100 WHERE id=:id"),
                   dict(user=user, id=billing))
        with pytest.raises(HTTPException) as missing:
            begin_attempt(db, uuid.uuid4(), billing, **params)
        assert missing.value.status_code == 404
        for change in (dict(subtotal=99), dict(deadline=1), dict(context=dict(context, actor_sub="other"))):
            with pytest.raises(HTTPException) as conflict:
                begin_attempt(db, tenant, billing, **(params | change))
            assert conflict.value.status_code == 409
        with db.begin_nested() as pending:
            begin_attempt(db, tenant, billing, **params)
            pending.rollback()
        assert db.scalar(text("SELECT count(*) FROM payment_card_attempts")) == 0
        metadata = text("SELECT metadata FROM billing_records WHERE id=:id")
        assert "connect_transfer_enabled" not in db.scalar(metadata, dict(id=billing))
        first = begin_attempt(db, tenant, billing, **params)
        assert first["fee_policy"] == dict(include_tax_fee=True, cards=0, international=0, subtotal_cents=100)
        retry = dict(params, fee_settings={"include_tax_fee": False}, transfers=True)
        assert begin_attempt(db, tenant, billing, **retry) == first
        assert db.scalar(metadata, dict(id=billing)) == dict(meta, unrelated="omit", connect_transfer_enabled=False)
        with pytest.raises(HTTPException) as changed:
            begin_attempt(db, tenant, billing, **dict(params, address={}))
        assert changed.value.status_code == 409
        taxed = freeze_tax(db, tenant, billing, first, {"subtotal_cents": 100, "expires_at": 4102444800})
        bind_intent(db, tenant, billing, taxed, "pi_test")
        bound = dict(taxed, intent_id="pi_test")
        db.exec_driver_sql((migrations / "0092.sql").read_text())
        mode = text("SELECT stripe_livemode FROM billing_records WHERE id=:id")
        for intent, live in (("pi_other", False), ("pi_test", True), ("pi_test", 0)):
            with pytest.raises(HTTPException) as mismatch:
                record_capture_mode(db, tenant, billing, bound, intent_id=intent, livemode=live)
            assert mismatch.value.status_code == 409
        with db.begin_nested() as pending:
            record_capture_mode(db, tenant, billing, bound, intent_id="pi_test", livemode=False)
            assert db.scalar(mode, dict(id=billing)) is False
            pending.rollback()
        assert db.scalar(mode, dict(id=billing)) is None
        for _ in range(2):
            record_capture_mode(db, tenant, billing, bound, intent_id="pi_test", livemode=False)
        for replacement in (True, None):
            with pytest.raises(IntegrityError, match="Stripe mode is immutable"), db.begin_nested():
                db.execute(text("UPDATE billing_records SET stripe_livemode=:live WHERE id=:id"),
                           dict(live=replacement, id=billing))
        assert db.scalar(mode, dict(id=billing)) is False
        assert capture_allowed(db, tenant, billing, bound)
        with pytest.raises(HTTPException) as stale:
            record_cancellation(db, tenant, billing, dict(bound, intent_id="pi_other"))
        assert stale.value.status_code == 409
        with db.begin_nested() as pending:
            assert record_cancellation(db, tenant, billing, bound)
            assert not record_cancellation(db, tenant, billing, bound)
            assert not capture_allowed(db, tenant, billing, bound)
            pending.rollback()
        assert capture_allowed(db, tenant, billing, bound)
        db.execute(text("UPDATE billing_records SET amount=125 WHERE id=:id"), dict(id=billing))
        with pytest.raises(HTTPException) as repriced:
            begin_attempt(db, tenant, billing, **dict(params, subtotal=125))
        assert repriced.value.status_code == 409
        with pytest.raises(HTTPException) as capture:
            capture_allowed(db, tenant, billing, bound)
        assert capture.value.status_code == 409


@pytest.fixture
def bound_card(journal_record):
    from controlplane_events.outbox import OUTBOX_DDL
    from hypermesh_service.payment_card_attempt import begin_attempt
    from hypermesh_service.payment_card_intent import bind_intent, freeze_tax

    engine, tenant, billing, seed = journal_record
    user = str(uuid.uuid4())
    meta = dict(organization_id=str(uuid.uuid4()), lease_id=str(uuid.uuid4()), actor_sub="payer")
    seed(meta)
    context = dict(meta, user_id=user, tenant_id=tenant, billing_record_id=billing, payment_rail="fiat_usd")
    migrations = Path(schema_startup.__file__).parent / "migrations"
    with engine.begin() as db:
        for name in ("0079.sql", "0087.sql", "0089.sql", "0092.sql"):
            db.exec_driver_sql((migrations / name).read_text())
        db.exec_driver_sql(OUTBOX_DDL)
        db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
        db.execute(text("UPDATE billing_records SET status='pending', user_id=:user,amount=100 WHERE id=:id"),
                   dict(user=user, id=billing))
        first = begin_attempt(db, tenant, billing, context=context, subtotal=100, address={"country": "US"},
                              product="product", livemode=False, platform=None, deadline=4102444800,
                              transfers=False, fee_settings={})
        tax = dict(subtotal_cents=100, total_cents=109, expires_at=4102444800, id="taxcalc_test")
        taxed = freeze_tax(db, tenant, billing, first, tax)
        bind_intent(db, tenant, billing, taxed, "pi_test")
        bound = dict(taxed, intent_id="pi_test")
    return engine, tenant, billing, bound


def test_card_settlement_postgres(bound_card, monkeypatch):
    from fastapi import HTTPException
    from hypermesh_service import payment_card_settlement as settlement
    from hypermesh_service.payment_usd_events import EventIdentity

    engine, tenant, billing, bound = bound_card
    event = EventIdentity(event_id="evt_first", payload_sha256="a" * 64)
    capture = settlement.CardCapture(intent_id="pi_test", charge_id="ch_test", livemode=False,
                                     amount_captured=109, created=3900, address_matches=True,
                                     international=True)

    def deliver(message, evidence=capture):
        return settlement.settle_card(engine, uuid.UUID(tenant), uuid.UUID(billing), message, bound, evidence)

    def state():
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
            return tuple(db.execute(text("""
                SELECT status, stripe_livemode, metadata->>'stripe_charge_id',
                       (SELECT count(*) FROM payment_usd_events),
                       (SELECT coalesce(sum(cards),0) FROM payment_card_country_counts),
                       (SELECT count(*) FROM service_outbox)
                FROM billing_records WHERE id=:bill
            """), {"bill": billing}).one())

    enqueue = settlement.enqueue_card_success

    def interrupt(*args):
        enqueue(*args)
        raise RuntimeError("after staging")

    with monkeypatch.context() as patch:
        patch.setattr(settlement, "enqueue_card_success", interrupt)
        with pytest.raises(RuntimeError, match="after staging"):
            deliver(event)
    for altered in (dict(amount_captured=100), dict(address_matches=False),
                    dict(created=4102444801), dict(livemode=True)):
        with pytest.raises(HTTPException) as rejected:
            deliver(event, capture.model_copy(update=altered))
        assert rejected.value.status_code == 409
    assert state() == ("pending", None, None, 0, 0, 0)
    assert deliver(event) == (uuid.UUID(billing), False)
    assert deliver(event) == (uuid.UUID(billing), True)
    second = EventIdentity(event_id="evt_second", payload_sha256="b" * 64)
    with pytest.raises(HTTPException) as changed:
        deliver(second, capture.model_copy(update={"charge_id": "ch_other"}))
    assert changed.value.status_code == 409
    assert deliver(second) == (uuid.UUID(billing), False)
    assert state() == ("succeeded", False, "ch_test", 2, 1, 1)


def test_card_success_outbox_postgres(bound_card):
    import json
    from fastapi import HTTPException
    from hypermesh_service.payment_card_outbox import enqueue_card_success

    engine, tenant, billing, bound = bound_card
    tax = bound["tax"]
    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
        with pytest.raises(HTTPException) as pending:
            enqueue_card_success(db, tenant, billing, bound)
        assert pending.value.status_code == 409
        facts = dict(stripe_charge_id="ch_test", stripe_payment_intent_id="pi_test",
                     stripe_livemode=False, stripe_card_tax=tax)
        db.execute(text("""UPDATE billing_records SET status='succeeded', metadata=metadata || CAST(:facts AS jsonb)
                           WHERE id=:id"""), dict(facts=json.dumps(facts), id=billing))
        with db.begin_nested() as conflicting:
            db.execute(text("""UPDATE billing_records SET metadata=metadata || CAST(:other AS jsonb)
                               WHERE id=:id"""), dict(other=json.dumps({"payment_intent_id": "pi_other"}), id=billing))
            with pytest.raises(HTTPException) as mismatch:
                enqueue_card_success(db, tenant, billing, bound)
            assert mismatch.value.status_code == 409
            conflicting.rollback()
        with db.begin_nested() as staged:
            enqueue_card_success(db, tenant, billing, bound)
            staged.rollback()
        assert db.scalar(text("SELECT count(*) FROM service_outbox")) == 0
        expected = uuid.uuid5(uuid.NAMESPACE_URL, f"payment-service:{tenant}:{billing}:payment.succeeded.v3")
        for _ in range(2):
            assert enqueue_card_success(db, tenant, billing, bound) == expected
        envelope = db.execute(text("SELECT envelope FROM service_outbox")).scalar_one()
        assert envelope["payload"]["amount_cents"] == 100
        assert envelope["payload"]["processor_reference"] == "pi_test"
        assert envelope["correlation_id"] == billing
        db.execute(text("UPDATE service_outbox SET envelope=jsonb_set(envelope,'{payload,amount_cents}','101')"))
        with pytest.raises(HTTPException) as conflict:
            enqueue_card_success(db, tenant, billing, bound)
        assert conflict.value.status_code == 409


def test_card_intent_postgres(journal_record):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from fastapi import HTTPException
    from hypermesh_service.payment_card_intent import bind_intent, freeze_tax

    engine, tenant, billing, seed = journal_record
    seed({})
    scope = text("SELECT set_config('app.current_tenant_id', :tenant, true)")
    expected = dict(context={}, address={}, tax={"id": "taxcalc_test"}, product_id="product",
                    livemode=False, platform_id=None, deadline=10, intent_id=None, fee_policy=None)
    with engine.begin() as db:
        db.exec_driver_sql((Path(schema_startup.__file__).parent / "migrations/0079.sql").read_text())
        db.execute(scope, {"tenant": tenant})
        db.execute(text("""
            INSERT INTO payment_card_attempts
                (tenant_id,billing_record_id,context,address,tax,product_id,livemode,deadline)
            VALUES (:tenant,:billing,'{}','{}',NULL,'product',false,10)
        """), dict(tenant=tenant, billing=billing))
        original = dict(expected, tax=None)
        with pytest.raises(HTTPException) as changed:
            freeze_tax(db, tenant, billing, dict(original, address={"country": "US"}), expected["tax"])
        assert changed.value.status_code == 409
        with db.begin_nested() as pending:
            freeze_tax(db, tenant, billing, original, {"id": "taxcalc_rollback"})
            pending.rollback()
        assert freeze_tax(db, tenant, billing, original, expected["tax"]) == expected
        with pytest.raises(HTTPException) as different:
            freeze_tax(db, tenant, billing, original, {"id": "taxcalc_other"})
        assert different.value.status_code == 409
        with pytest.raises(HTTPException) as missing:
            bind_intent(db, uuid.uuid4(), billing, expected, "pi_test")
        assert missing.value.status_code == 404
        with pytest.raises(HTTPException) as stale:
            bind_intent(db, tenant, billing, dict(expected, deadline=11), "pi_test")
        assert stale.value.status_code == 409
        with db.begin_nested() as pending:
            assert bind_intent(db, tenant, billing, expected, "pi_rollback")
            pending.rollback()

    barrier = Barrier(2, timeout=15)

    def deliver():
        with engine.begin() as db:
            db.execute(scope, {"tenant": tenant})
            barrier.wait()
            return bind_intent(db, tenant, billing, expected, "pi_test")

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(deliver) for _ in range(2)]
        assert sorted(job.result(timeout=30) for job in jobs) == [False, True]
    with engine.begin() as db:
        db.execute(scope, {"tenant": tenant})
        with pytest.raises(HTTPException) as conflict:
            bind_intent(db, tenant, billing, expected, "pi_other")
        assert conflict.value.status_code == 409
        assert not bind_intent(db, tenant, billing, expected, "pi_test")
        replay = freeze_tax(db, tenant, billing, original, expected["tax"])
        assert replay == dict(expected, intent_id="pi_test")


def test_card_mix_postgres(owner_schema):
    from hypermesh_service.payment_card_mix import card_mix, count_settlement

    engine, _ = owner_schema
    migration = Path(schema_startup.__file__).parent / "migrations/0089.sql"
    scope = dict(livemode=False, platform=None)
    with engine.begin() as db:
        db.exec_driver_sql(migration.read_text())
        db.execute(text("""
            INSERT INTO payment_card_country_counts VALUES
                (false, '', now() - interval '90 days', 2, 1),
                (false, '', now() - interval '91 days', 5, 5)
        """))
        assert card_mix(db, **scope) == {"cards": 2, "international": 1}
        with db.begin_nested() as pending:
            count_settlement(db, **scope, international=True)
            assert card_mix(db, **scope) == {"cards": 3, "international": 2}
            pending.rollback()
        for value in (True, False, None):
            count_settlement(db, **scope, international=value)
        assert card_mix(db, **scope) == {"cards": 4, "international": 2}
    with engine.begin() as db:
        # The exact 90-day boundary from the first transaction has now expired.
        assert card_mix(db, **scope) == {"cards": 2, "international": 1}
        for live, platform in ((True, None), (False, "acct_other")):
            assert card_mix(db, livemode=live, platform=platform) == {"cards": 0, "international": 0}


def test_payment_usd_status_postgres(journal_record, monkeypatch):
    import json
    from secrets import token_hex
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import payment_usd_status as api
    from hypermesh_service.data_credentials import PAYOUTS

    engine, tenant, billing, seed = journal_record
    body = dict(billing_record_id=billing, organization_id=str(uuid.uuid4()),
                user_id=str(uuid.uuid4()), subject="payer")
    meta = dict(organization_id=body["organization_id"], actor_sub="payer", lease_id=str(uuid.uuid4()))
    seed(meta)
    ddl = (Path(schema_startup.__file__).parent / "migrations/0079.sql").read_text()
    with engine.begin() as db:
        db.exec_driver_sql(ddl)
        db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
        db.execute(text("UPDATE billing_records SET user_id=:user,amount=200 WHERE id=:billing"),
                   dict(user=body["user_id"], billing=billing))
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    token = token_hex(32)
    monkeypatch.setenv(api.USD_STATUS, token)
    with TestClient(app) as client:
        def status(target=tenant, **changes):
            return client.post(f"/hypermesh/internal/payments/{target}/usd-status", json=body | changes)

        assert status().status_code == 403
        client.headers["Authorization"] = "Bearer " + token
        for key in ("user_id", "organization_id", "subject"):
            assert status(**{key: str(uuid.uuid4())}).status_code == 403
        assert status().json()["payment"]["payment_intent_id"] is None
        context = dict(meta, tenant_id=tenant, billing_record_id=billing, user_id=body["user_id"],
                       payment_rail="fiat_usd")
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
            db.execute(text("""
                INSERT INTO payment_card_attempts
                (tenant_id,billing_record_id,context,address,tax,product_id,livemode,deadline,intent_id)
                VALUES (:tenant,:billing,CAST(:ctx AS jsonb),CAST(:address AS jsonb),CAST(:tax AS jsonb),
                        'private',false,1,'pi_test')
            """), dict(tenant=tenant, billing=billing, ctx=json.dumps(context), address='{"street":"private"}',
                       tax=json.dumps(dict(total_cents=220, tax_cents=20, platform_fee_cents=10, id="private"))))
        seed(dict(meta, usd_paid_at="2026-12-30T00:00:00Z"))
        reply = status()
        assert reply.headers["cache-control"] == "no-store" and "private" not in reply.text
        assert reply.json()["payment"] == dict(billing_record_id=billing, currency="usd", amount_cents=200,
                                               status="succeeded", payment_intent_id="pi_test", tax_cents=20,
                                               total_cents=220, paid_total_cents=220, platform_fee_cents=10)
        assert status(str(uuid.uuid4())).json()["payment"] is None
        assert status(billing_record_id=str(uuid.uuid4())).json()["payment"] is None
        seed(dict(meta, stripe_payment_intent_id="pi_test", usd_paid_at="2026-12-30T00:00:00Z"))
        assert status().json() == reply.json()
        seed(dict(meta, stripe_payment_intent_id="pi_test", payment_intent_id="pi_other"))
        assert status().status_code == 409
        seed(dict(meta, stripe_payment_intent_id="pi_other", usd_paid_at="2026-12-30T00:00:00Z"))
        assert status().status_code == 409
        seed(meta)
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
            db.execute(text("UPDATE payment_card_attempts SET intent_id='pi_test_secret_private'"))
        malformed = status()
        assert malformed.status_code == 409 and "private" not in malformed.text
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
            db.execute(text("UPDATE payment_card_attempts SET intent_id='pi_test'"))
        seed(dict(meta, lease_id=str(uuid.uuid4())))
        assert status().status_code == 409
        seed(meta, scope="other")
        assert status().json()["payment"] is None
        monkeypatch.setenv(PAYOUTS, token)
        assert status().status_code == 503


def test_obligation_fixture_postgres(owner_schema, monkeypatch):
    from secrets import token_hex
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import marketplace_fixture as fixture, obligation_read as api

    engine, _ = owner_schema
    migrations = Path(schema_startup.__file__).parent / "migrations"
    ddl = (migrations / "0055.sql").read_text()
    scope = text("SELECT set_config('app.current_tenant_id', :tenant, true)")
    with engine.begin() as db:
        db.exec_driver_sql(ddl.split("CREATE TABLE billing_tax_orders")[0])
        db.exec_driver_sql(ddl[ddl.index("CREATE TABLE payment_obligation_handoffs"):
                               ddl.index("CREATE TABLE payment_settlement_intents")])
        db.exec_driver_sql((migrations / "0080.sql").read_text())
        db.exec_driver_sql((migrations / "0053.sql").read_text())
    for _ in range(2):
        fixture.reconcile(engine, payer=fixture.PAYER, commitment=fixture.USAGE_COMMITMENT)
    app = FastAPI()
    app.state.hm_persist = SimpleNamespace(engine=engine)
    app.include_router(api.router)
    token = token_hex(32)
    monkeypatch.setenv(api.OBLIGATIONS_READ, token)
    path = f"/hypermesh/internal/payments/{fixture.TENANT}/obligations"
    with TestClient(app) as client:
        for rail, lease in fixture.OBLIGATION_LEASES.items():
            body = {"include_payout_rail": True, "payout_rail": rail}
            assert client.post(path, json=body).status_code == 403
            reply = client.post(path, json=body, headers={"Authorization": "Bearer " + token})
            assert reply.status_code == 200
            row, = reply.json()["items"]
            assert (row["lease_id"], row["payout_rail"], row["host_org_id"]) == (lease, rail, fixture.PRIMARY)
    with engine.begin() as db:
        db.execute(scope, {"tenant": fixture.TENANT})
        db.execute(text("UPDATE payment_allocations SET refunded=true WHERE payout_rail='usd'"))
        with pytest.raises(ValueError, match="Conflicting TEST obligation"):
            fixture.prepare_obligations(db)


def test_atomic_usd_event_postgres(journal_record):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from fastapi import HTTPException
    from hypermesh_service.payment_usd_events import EventIdentity, apply_event

    engine, tenant, billing, seed = journal_record
    seed({})
    tenant, billing = uuid.UUID(tenant), uuid.UUID(billing)
    migrations = Path(schema_startup.__file__).parent / "migrations"
    with engine.begin() as db:
        for migration in ("0079.sql", "0087.sql"):
            db.exec_driver_sql((migrations / migration).read_text())

    event = EventIdentity(event_id="evt_capture", payload_sha256="a" * 64)
    barrier = Barrier(2, timeout=15)

    def change(db):
        db.execute(text("""
            UPDATE billing_records SET metadata=jsonb_set(metadata, '{changes}',
                to_jsonb(COALESCE((metadata->>'changes')::int, 0) + 1))
            WHERE tenant_id=:tenant AND id=:bill
        """), dict(tenant=tenant, bill=billing))
        return billing

    def deliver():
        barrier.wait()
        return apply_event(engine, tenant, event, change, expected_bill=billing)

    with pytest.raises(HTTPException) as mismatch:
        apply_event(engine, tenant, event, change, expected_bill=uuid.uuid4())
    assert mismatch.value.status_code == 409
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(deliver) for _ in range(2)]
        assert sorted(job.result(timeout=30) for job in jobs) == [(billing, False), (billing, True)]
    changed = EventIdentity(event_id=event.event_id, payload_sha256="b" * 64)
    for identity, bill in ((changed, billing), (event, uuid.uuid4())):
        with pytest.raises(HTTPException) as conflict:
            apply_event(engine, tenant, identity, change, expected_bill=bill)
        assert conflict.value.status_code == 409
    assert apply_event(engine, tenant, event, change) == (billing, True)
    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": str(tenant)})
        assert db.scalar(text("SELECT metadata->>'changes' FROM billing_records WHERE id=:bill"),
                         {"bill": billing}) == "1"


def test_payment_usd_events_postgres(journal_record):
    from sqlalchemy.exc import IntegrityError

    engine, tenant, billing, seed = journal_record
    seed({})
    migrations = Path(schema_startup.__file__).parent / "migrations"
    scope = text("SELECT set_config('app.current_tenant_id', :tenant, true)")
    insert = text("""
        INSERT INTO payment_usd_events (tenant_id, event_id, payload_sha256, billing_record_id)
        VALUES (:tenant, :event, :digest, :billing)
    """)
    params = dict(tenant=tenant, event="evt_replay", digest="a" * 64, billing=billing)
    with engine.begin() as db:
        for migration in ("0079.sql", "0087.sql"):
            db.exec_driver_sql((migrations / migration).read_text())
        db.execute(scope, params)
        with db.begin_nested() as pending:
            db.execute(insert, params)
            pending.rollback()
        db.execute(insert, params)
        with pytest.raises(IntegrityError), db.begin_nested():
            db.execute(insert, dict(params, digest="b" * 64))
        other = dict(params, tenant=str(uuid.uuid4()))
        db.execute(scope, other)
        with pytest.raises(IntegrityError), db.begin_nested():
            db.execute(insert, other)
        other["billing"] = str(uuid.uuid4())
        db.execute(text("""
            INSERT INTO billing_records (id, tenant_id, scope, actor, payment_type, currency, status)
            VALUES (:billing,:tenant,'invoice','user','stripe_invoice','usd','succeeded')
        """), other)
        db.execute(insert, other)
        assert db.scalar(text("""
            SELECT relrowsecurity AND relforcerowsecurity FROM pg_class
            WHERE oid='payment_usd_events'::regclass
        """))


def test_startup_actor_bans(directory_membership):
    from hypermesh_service import startup_owners as api
    from hypermesh_service.operator_bans import _scope

    engine, ids = directory_membership
    args = dict(owner=api.OWNER, tenant=api.TENANT, subject=api.SUBJECT,
                other=ids["other"], platform=uuid.uuid4())
    with engine.begin() as db:
        _scope(db, api.TENANT)
        api.current(db, "a" * 64, provision=True, bind=True)
        assert api.startup_actor_allowed(db)
        _scope(db)
        db.execute(text("""
            INSERT INTO users(id,tenant_id,keycloak_sub,first_name,last_name,email,gender,is_active)
            VALUES (:platform,NULL,:subject,'Test','Owner','platform@example.org','unknown',false)
        """), args)
        assert not api.startup_actor_allowed(db)
        _scope(db)
        db.execute(text("UPDATE users SET is_active=true, deleted_at=now() WHERE id=:platform"), args)
        assert not api.startup_actor_allowed(db)
        _scope(db)
        db.execute(text("UPDATE users SET deleted_at=NULL WHERE id=:platform"), args)
        for tenant, target in [(ids["other"], api.OWNER), (api.TENANT, api.OWNER),
                               (api.TENANT, args["platform"])]:
            _scope(db, tenant)
            ban = uuid.uuid4()
            db.execute(text("""
                INSERT INTO operator_bans(id,tenant_id,subject_kind,subject_id,reason,created_by,created_at)
                VALUES (:id,:tenant,'user',:target,'fixture','fixture',now())
            """), dict(id=ban, tenant=tenant, target=target))
            assert api.startup_actor_allowed(db) == (tenant != api.TENANT)
            assert db.scalar(text("SELECT current_setting('app.current_tenant_id')")) == str(api.TENANT)
            if tenant == api.TENANT:
                db.execute(text("UPDATE operator_bans SET lifted_at=now() WHERE id=:id"), {"id": ban})
                assert api.startup_actor_allowed(db)


def test_organization_membership_changes(directory_membership, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import organization_directory, organization_memberships as api

    engine, ids = directory_membership
    ids.update({k: uuid.uuid4() for k in ("org", "second", "admin", "platform", "identity", "ban")})
    with engine.begin() as db:
        db.exec_driver_sql((Path(schema_startup.__file__).parent / "migrations/0064.sql").read_text())
        for sql in (
            "INSERT INTO authority_networks(id) VALUES ('net')",
            "INSERT INTO authority_tenants VALUES (:tenant,'net')",
            "INSERT INTO organizations(id,tenant_id,legal_name) VALUES (:org,:tenant,'A'),(:second,:tenant,'B')",
            """INSERT INTO users(id,tenant_id,keycloak_sub,first_name,last_name,email,gender,is_active) VALUES
                (:admin,:tenant,'owner','O','A','owner@example.org','unknown',true),
                (:platform,NULL,'owner','O','A','owner@example.org','unknown',true),
                (:identity,NULL,'verified','A','B','member@example.org','unknown',true)""",
            """INSERT INTO identity_org_memberships VALUES
                (:tenant,:org,:admin,'admin',false,true),(:tenant,:second,:admin,'admin',false,true)""",
        ):
            db.execute(text(sql), ids)
    app = FastAPI()
    app.include_router(api.router)
    app.include_router(organization_directory.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    read, write = token_hex(32), token_hex(32)
    monkeypatch.setenv(api.USER_ORG_DIRECTORY, read)
    monkeypatch.setenv(api.USER_MEMBERSHIP_WRITE, write)
    tenant, person = str(ids["tenant"]), str(ids["person"])
    orgs = [str(ids[key]) for key in ("org", "second")]
    lookup = dict(tenant_id=tenant, subject="verified")
    change = dict(tenant_id=tenant, subject="owner", user_id=person, operation="set",
                  role="member", can_purchase_leases=True)
    path = "organization-membership/change"

    with TestClient(app) as client:
        def post(operation, body, token=read, header=tenant):
            return client.post("/hypermesh/internal/user/" + operation, json=body,
                               headers={"Authorization": "Bearer " + token, "X-Tenant-ID": header})

        def invite(org):
            return post(path, dict(change, organization_id=org), write).status_code

        first = dict(change, organization_id=orgs[0])
        assert post(path, first).status_code == 403
        assert post(path, first, write, str(ids["other"])).status_code == 403
        assert post(path, dict(first, subject="verified"), write).status_code == 403
        with engine.begin() as db:
            db.execute(text("UPDATE users SET is_active=false WHERE id=:identity"), ids)
        assert invite(orgs[0]) == 404
        with engine.begin() as db:
            db.execute(text("UPDATE users SET is_active=true WHERE id=:identity"), ids)
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(invite, orgs))
        assert sorted(statuses) == [200, 403]
        org = orgs[statuses.index(200)]
        target = dict(lookup, organization_id=org)
        assert post("organization-member", target).json()["member"] == dict(
            user_id=person, role="member", can_purchase_leases=True)
        purchases = dict(lookup, organization_id=None, purchase_only=True)
        assert post("organization-member", purchases).json()["organizations"] == [org]
        foreign = dict(purchases, organization_id=orgs[statuses.index(403)])
        assert post("organization-member", foreign).json()["organizations"] == []
        assert post("organization-members", target).status_code == 403
        assert post("member-organizations", lookup).json()["total"] == 1
        edit = dict(change, organization_id=org, role="admin", can_purchase_leases=False)
        assert post(path, edit, write).json() == dict(edit, enabled=True)
        assert post("organization-member", target).json()["member"]["role"] == "admin"
        assert post("organization-member", purchases).json()["organizations"] == []
        revoke = dict(edit, operation="revoke")
        assert post(path, revoke, write).json() == dict(revoke, enabled=False)
        assert post("organization-member", target).json()["member"] is None
        assert post("member-organizations", lookup).json()["total"] == 0
        rows = post("organization-members", dict(target, subject="owner")).json()["items"]
        assert dict(user_id=person, role="admin", can_purchase_leases=False, enabled=False) in rows
        with engine.begin() as db:
            db.execute(text("""
                INSERT INTO operator_bans(id,tenant_id,subject_kind,subject_id,reason,created_by,created_at)
                VALUES (:ban,:tenant,'user',:platform,'fixture','fixture',now())
            """), ids)
        assert invite(org) == 403


def test_verification_status_postgres(owner_schema):
    from hypermesh_service.verification_status import Binding, Status, current, publish

    engine, _ = owner_schema
    migration = Path(schema_startup.__file__).parent / "migrations/0090.sql"
    binding = Binding(tenant_id=uuid.uuid4(), member_id=uuid.uuid4(), subject_digest="a" * 64)
    other = binding.model_copy(update={"subject_digest": "b" * 64})
    closed = Status(revision=5, identity_verified=False, research_until=None, retired=True)
    with engine.begin() as db:
        db.exec_driver_sql(migration.read_text())
        db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"),
                   {"tenant": str(binding.tenant_id)})
        expiry = db.scalar(text("SELECT extract(epoch FROM now())::bigint + 3600"))
        active = Status(revision=1, identity_verified=True, research_until=expiry, retired=False)
        assert current(db, binding) is None
        assert publish(db, binding, active)
        assert current(db, binding) == active
        assert current(db, other) is None
        for field in ("tenant_id", "member_id"):
            assert current(db, binding.model_copy(update={field: uuid.uuid4()})) is None
        assert not publish(db, other, closed)
        for revision, verified, grant in ((2, False, expiry), (3, True, 1), (4, True, None)):
            assert publish(db, binding, Status(revision=revision, identity_verified=verified,
                                               research_until=grant, retired=False))
            assert current(db, binding).research_until is None
            assert not publish(db, binding, active)
        assert publish(db, binding, closed)
        assert not publish(db, binding, active.model_copy(update={"revision": 6}))
        assert current(db, binding) == closed


def test_wallet_binding_replay(directory_membership, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from secrets import token_hex
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from hypermesh_service import wallet_bindings as api

    engine, _ = directory_membership
    with engine.begin() as db:
        db.exec_driver_sql((Path(schema_startup.__file__).parent / "migrations/0078.sql").read_text())
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    read, write = token_hex(32), token_hex(32)
    monkeypatch.setenv(api.USER_WALLET_READ, read)
    monkeypatch.setenv(api.USER_WALLET_WRITE, write)
    path = "/hypermesh/internal/user/wallet-binding"
    address = "0x52908400098527886E0F7030069857D2E4169EE7"
    first = dict(subject="alice", email=None, wallet_address=address.lower(), command_id=str(uuid.uuid4()))
    second = dict(first, subject="bob", command_id=str(uuid.uuid4()))
    with TestClient(app) as client:
        def bind(body):
            return client.post(path + "/bind", json=body, headers={"Authorization": "Bearer " + write})

        def lookup(subject):
            reply = client.post(path, json={"subject": subject}, headers={"Authorization": "Bearer " + read})
            assert reply.status_code == 200 and reply.headers["cache-control"] == "no-store"
            assert reply.json()["subject"] == subject
            return reply.json()["binding"]

        assert lookup("alice") is None
        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.map(bind, [first, first])
        assert a.json() == b.json() and a.json()["binding"]["wallet_address"] == address
        assert lookup("alice")["wallet_address"] == address
        assert bind(dict(first, email="other@example.org")).status_code == 409
        rejected = bind(second).json()
        assert rejected["status"] == "rejected" and lookup("bob") is None
        new = dict(first, wallet_address="0x" + "1"*40, command_id=None)
        assert bind(new).json()["status"] == "applied"
        assert bind(second).json() == rejected
        assert bind(first).json() == a.json()
        assert lookup("alice")["wallet_address"] == new["wallet_address"]
        assert bind(dict(second, command_id=str(uuid.uuid4()))).json()["status"] == "applied"
