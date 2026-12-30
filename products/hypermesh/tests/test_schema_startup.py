import pytest
from pathlib import Path
from hypermesh_service import schema_startup
from hypermesh_service.owner_version import bundle_path

_REPO = Path(__file__).resolve().parents[1]

_OWNER_MIGRATIONS_COPY = (
    "COPY products/hypermesh/src/hypermesh_service/migrations/ /opt/owner-schema/"
)


def _migrations_dir() -> Path:
    import os
    if bundle := os.environ.get("HYPERMESH_TEST_OWNER_SCHEMA"):
        return Path(bundle).parent
    return bundle_path().parent


def _assert_owner_migration_file(name: str) -> None:
    assert (_migrations_dir() / name).is_file()



def test_startup_requires_explicit_database_url(monkeypatch):
    monkeypatch.delenv('DATABASE_URL', raising=False)
    with pytest.raises(ValueError, match='DATABASE_URL is required'):
        schema_startup.main()


def test_startup_uses_the_installed_psycopg_driver(monkeypatch, tmp_path):
    seen = {}
    bundle = tmp_path / '0001.sql'
    bundle.write_text('CREATE TABLE fixture(id integer);\n')

    def fake_engine(url, **options):
        seen['url'] = url
        assert options['pool_size'] == 1
        assert options['max_overflow'] == 0
        raise RuntimeError('stop')

    monkeypatch.setenv('DATABASE_URL', 'postgresql://plane_runtime:secret@postgres/hypermesh')
    monkeypatch.setenv('HYPERMESH_OWNER_SCHEMA_FILE', str(bundle))
    monkeypatch.setattr(schema_startup, 'create_engine', fake_engine)
    with pytest.raises(RuntimeError, match='stop'):
        schema_startup.main()
    assert seen['url'].startswith('postgresql+psycopg://plane_runtime:secret@')


def test_runtime_images_ship_all_owner_migrations():
    sql_files = sorted(_migrations_dir().glob('*.sql'))
    assert sql_files
    for image in ('Dockerfile', 'Dockerfile.core'):
        body = (_REPO / image).read_text()
        assert _OWNER_MIGRATIONS_COPY in body
        assert 'ENV HYPERMESH_OWNER_SCHEMA_FILE=/opt/owner-schema/0001.sql' in body
    names = {p.name for p in sql_files}
    assert names == {f'{i:04d}.sql' for i in range(1, max(int(n[:4]) for n in names) + 1)}


def test_billing_image_supplies_the_owner_schema_bundle():
    test_runtime_images_ship_all_owner_migrations()


def test_accounting_feature_preserves_previous_base_schema_identity(monkeypatch):
    import os
    if os.environ.get("HYPERMESH_TEST_OWNER_SCHEMA"):
        monkeypatch.setenv("HYPERMESH_OWNER_SCHEMA_FILE", os.environ["HYPERMESH_TEST_OWNER_SCHEMA"])
    from hypermesh_service.owner_version import expected_versions, expected_digest, version_matches
    versions = expected_versions(expected_digest())
    assert versions[-1][0] == '0011_selling_holds'
    assert len(versions) == 11
    assert version_matches(versions, expected_digest())


def test_accounting_feature_installs_once_and_rejects_drift(monkeypatch):
    import os
    if os.environ.get("HYPERMESH_TEST_OWNER_SCHEMA"):
        monkeypatch.setenv("HYPERMESH_OWNER_SCHEMA_FILE", os.environ["HYPERMESH_TEST_OWNER_SCHEMA"])
    from types import SimpleNamespace
    import hashlib
    from hypermesh_service.owner_version import accounting_upgrade_text
    class Connection:
        def __init__(self, digest=None): self.digest=digest; self.ddl=[]
        def scalar(self, query): return self.digest is not None
        def exec_driver_sql(self, ddl): self.ddl.append(ddl)
        def execute(self, query, parameters=None):
            if str(query).startswith('INSERT'): self.digest=parameters['digest']
            return SimpleNamespace(scalar_one_or_none=lambda:self.digest)
    connection = Connection()
    schema_startup._accounting_schema(connection)
    assert connection.digest == hashlib.sha256(accounting_upgrade_text().encode()).hexdigest()
    assert connection.ddl.count(accounting_upgrade_text()) == 1
    prior=list(connection.ddl)
    schema_startup._accounting_schema(connection)
    assert connection.ddl == prior
    assert connection.ddl.count(accounting_upgrade_text()) == 1
    with pytest.raises(ValueError, match='identity differs'):
        schema_startup._accounting_schema(Connection('drifted'))


def test_bot_feature_installs_once_and_rejects_drift(monkeypatch):
    import os
    if os.environ.get("HYPERMESH_TEST_OWNER_SCHEMA"):
        monkeypatch.setenv("HYPERMESH_OWNER_SCHEMA_FILE", os.environ["HYPERMESH_TEST_OWNER_SCHEMA"])
    from types import SimpleNamespace
    class Connection:
        def __init__(self, digest=None): self.digest=digest; self.ddl=[]
        def exec_driver_sql(self, ddl): self.ddl.append(ddl)
        def execute(self, query, parameters=None):
            if str(query).startswith('INSERT'): self.digest=parameters['digest']
            return SimpleNamespace(scalar_one_or_none=lambda:self.digest)
    connection = Connection()
    schema_startup._bot_schema(connection)
    assert len(connection.ddl) == 1
    assert 'FORCE ROW LEVEL SECURITY' in connection.ddl[0]
    schema_startup._bot_schema(connection)
    assert len(connection.ddl) == 1
    with pytest.raises(ValueError, match='identity differs'):
        schema_startup._bot_schema(Connection('drifted'))


def test_bot_migration_reads_configured_bundle_and_is_shipped(monkeypatch, tmp_path):
    from hypermesh_service.owner_version import bot_upgrade_text
    marker = '-- isolated owner bundle'
    (tmp_path / '0013.sql').write_text(marker)
    monkeypatch.setenv('HYPERMESH_OWNER_SCHEMA_FILE', str(tmp_path / '0001.sql'))
    assert bot_upgrade_text() == marker
    _assert_owner_migration_file('0013.sql')


def test_org_accounting_feature_preserves_prior_migrations_and_refuses_drift(monkeypatch):
    import os
    from types import SimpleNamespace
    if os.environ.get('HYPERMESH_TEST_OWNER_SCHEMA'):
        monkeypatch.setenv('HYPERMESH_OWNER_SCHEMA_FILE',os.environ['HYPERMESH_TEST_OWNER_SCHEMA'])
    class Connection:
        def __init__(self,digest=None):self.digest=digest;self.ddl=[]
        def exec_driver_sql(self,ddl):self.ddl.append(ddl)
        def execute(self,query,parameters=None):
            if str(query).startswith('INSERT'):self.digest=parameters['digest']
            return SimpleNamespace(scalar_one_or_none=lambda:self.digest)
    connection=Connection()
    schema_startup._organization_accounting_schema(connection)
    assert len(connection.ddl)==1
    assert 'Original quota scope is immutable' in connection.ddl[0]
    schema_startup._organization_accounting_schema(connection)
    assert len(connection.ddl)==1
    with pytest.raises(ValueError,match='identity differs'):
        schema_startup._organization_accounting_schema(Connection('drifted'))
    _assert_owner_migration_file('0014.sql')


def test_organization_migration_accepts_driver_parameter_parsing(monkeypatch):
    import os
    if os.environ.get("HYPERMESH_TEST_OWNER_SCHEMA"):
        monkeypatch.setenv("HYPERMESH_OWNER_SCHEMA_FILE", os.environ["HYPERMESH_TEST_OWNER_SCHEMA"])
    # exec_driver_sql passes an empty parameter mapping to psycopg. Literal
    # percent signs must not be mistaken for positional placeholders.
    from psycopg._queries import _query2pg_nocache
    from hypermesh_service.owner_version import organization_accounting_upgrade_text
    query = organization_accounting_upgrade_text().encode()
    parsed = _query2pg_nocache(query, "utf-8")
    assert parsed[0] == query


def test_lease_decision_migration_installs_once_and_is_shipped(monkeypatch, tmp_path):
    from types import SimpleNamespace
    migration = '-- isolated lease decisions'
    (tmp_path / '0015.sql').write_text(migration)
    monkeypatch.setenv('HYPERMESH_OWNER_SCHEMA_FILE', str(tmp_path / '0001.sql'))
    class Connection:
        digest = None
        def __init__(self): self.ddl = []
        def exec_driver_sql(self, ddl): self.ddl.append(ddl)
        def execute(self, query, parameters=None):
            if str(query).startswith('INSERT'): self.digest = parameters['digest']
            return SimpleNamespace(scalar_one_or_none=lambda: self.digest)
    connection = Connection()
    schema_startup._lease_decision_schema(connection)
    schema_startup._lease_decision_schema(connection)
    assert connection.ddl == [migration]
    connection.digest = 'changed'
    with pytest.raises(ValueError, match='identity differs'):
        schema_startup._lease_decision_schema(connection)
    _assert_owner_migration_file('0015.sql')


def test_gateway_key_migration_installs_once_and_is_shipped(monkeypatch, tmp_path):
    from types import SimpleNamespace
    migration = '-- isolated gateway key custody'
    (tmp_path / '0016.sql').write_text(migration)
    monkeypatch.setenv('HYPERMESH_OWNER_SCHEMA_FILE', str(tmp_path / '0001.sql'))
    class Connection:
        digest = None
        def __init__(self): self.ddl = []
        def exec_driver_sql(self, ddl): self.ddl.append(ddl)
        def execute(self, query, parameters=None):
            if str(query).startswith('INSERT'): self.digest = parameters['digest']
            return SimpleNamespace(scalar_one_or_none=lambda: self.digest)
    connection = Connection()
    schema_startup._gateway_key_schema(connection)
    schema_startup._gateway_key_schema(connection)
    assert connection.ddl == [migration]
    connection.digest = 'changed'
    with pytest.raises(ValueError, match='identity differs'):
        schema_startup._gateway_key_schema(connection)
    _assert_owner_migration_file('0016.sql')


def test_meter_schema_installs_once_and_rejects_drift(monkeypatch):
    import os
    if os.environ.get('HYPERMESH_TEST_OWNER_SCHEMA'):
        monkeypatch.setenv('HYPERMESH_OWNER_SCHEMA_FILE', os.environ['HYPERMESH_TEST_OWNER_SCHEMA'])
    from types import SimpleNamespace
    class Connection:
        def __init__(self, digest=None): self.digest=digest; self.ddl=[]
        def exec_driver_sql(self, ddl): self.ddl.append(ddl)
        def execute(self, query, parameters=None):
            if str(query).startswith('INSERT'): self.digest=parameters['digest']
            return SimpleNamespace(scalar_one_or_none=lambda:self.digest)
    connection = Connection()
    schema_startup._meter_reading_schema(connection)
    schema_startup._meter_reading_schema(connection)
    assert len(connection.ddl) == 1
    assert 'FORCE ROW LEVEL SECURITY' in connection.ddl[0]
    assert 'FOREIGN KEY (tenant_id,lease_id)' in connection.ddl[0]
    with pytest.raises(ValueError, match='identity differs'):
        schema_startup._meter_reading_schema(Connection('drifted'))
    _assert_owner_migration_file('0017.sql')


def test_meter_forward_schema_installs_once_and_rejects_drift(monkeypatch):
    import os
    from types import SimpleNamespace
    if os.environ.get('HYPERMESH_TEST_OWNER_SCHEMA'):
        monkeypatch.setenv('HYPERMESH_OWNER_SCHEMA_FILE',os.environ['HYPERMESH_TEST_OWNER_SCHEMA'])
    class Connection:
        def __init__(self,digest=None):self.digest=digest;self.ddl=[]
        def exec_driver_sql(self,ddl):self.ddl.append(ddl)
        def execute(self,query,parameters=None):
            if str(query).startswith('INSERT'):self.digest=parameters['digest']
            return SimpleNamespace(scalar_one_or_none=lambda:self.digest)
    connection=Connection()
    schema_startup._meter_forward_schema(connection);schema_startup._meter_forward_schema(connection)
    assert len(connection.ddl)==1
    assert 'FORCE ROW LEVEL SECURITY' in connection.ddl[0]
    assert 'FOREIGN KEY (tenant_id,lease_id,reading_id)' in connection.ddl[0]
    with pytest.raises(ValueError,match='identity differs'):schema_startup._meter_forward_schema(Connection('drift'))
    _assert_owner_migration_file('0018.sql')


def test_meter_admission_schema_installs_once_and_rejects_drift(monkeypatch):
    import os
    from types import SimpleNamespace
    if os.environ.get('HYPERMESH_TEST_OWNER_SCHEMA'):
        monkeypatch.setenv('HYPERMESH_OWNER_SCHEMA_FILE',os.environ['HYPERMESH_TEST_OWNER_SCHEMA'])
    class Connection:
        def __init__(self,digest=None):self.digest=digest;self.ddl=[]
        def exec_driver_sql(self,ddl):self.ddl.append(ddl)
        def execute(self,query,parameters=None):
            if str(query).startswith('INSERT'):self.digest=parameters['digest']
            return SimpleNamespace(scalar_one_or_none=lambda:self.digest)
    connection=Connection()
    schema_startup._meter_admission_schema(connection);schema_startup._meter_admission_schema(connection)
    assert len(connection.ddl)==1
    assert 'FORCE ROW LEVEL SECURITY' in connection.ddl[0]
    assert 'FOREIGN KEY (tenant_id,lease_id)' in connection.ddl[0]
    with pytest.raises(ValueError,match='identity differs'):schema_startup._meter_admission_schema(Connection('drift'))
    _assert_owner_migration_file('0019.sql')


def test_ready_installs_admission_after_forward_schema(monkeypatch):
    from types import SimpleNamespace
    calls = []
    versions = [('known', 'digest')]
    class Connection:
        def scalar(self, query):
            return 'plane' if 'current_schema()' == str(query).removeprefix('SELECT ') else True
        def execute(self, query, parameters=None):
            return SimpleNamespace(all=lambda: versions)
    monkeypatch.setattr(schema_startup, 'expected_versions', lambda digest: versions)
    monkeypatch.setattr(schema_startup, 'version_matches', lambda rows, digest: rows == versions)
    monkeypatch.setattr(schema_startup, 'upgrade_required', lambda: True)
    names = ('accounting', 'bot', 'organization_accounting', 'lease_decision',
             'gateway_key', 'meter_reading', 'meter_forward', 'meter_admission', 'client_machine', 'peer_inventory', 'peer_status', 'safety_retention', 'software_control', 'sustained_certification', 'certification_protocol', 'benchmark_claim', 'certification_shape', 'certification_policy', 'certification_suggestion', 'peer_lease_request', 'device_reboot_hold', 'fleet_management', 'gateway_control', 'peer_owner', 'squad_forum', 'squad_p384', 'quota_grant', 'admission_runtime_tag', 'runtime_image_ref', 'lease_gateway_run',
             'owner_host_drain', 'callback_lease', 'tunnel_revoke_audit', 'gateway_router_documents', 'auth_token_issuance', 'domain')
    for name in names:
        monkeypatch.setattr(schema_startup, f'_{name}_schema', lambda connection, name=name: calls.append(name))
    assert schema_startup._ready(Connection(), 'digest') is True
    assert calls == list(names)


def test_client_machine_schema_installs_once_and_rejects_drift(monkeypatch):
    import os
    from types import SimpleNamespace

    if owner_schema := os.environ.get('HYPERMESH_TEST_OWNER_SCHEMA'):
        monkeypatch.setenv('HYPERMESH_OWNER_SCHEMA_FILE', owner_schema)

    class Connection:
        def __init__(self, digest=None): self.digest, self.ddl = digest, []
        def exec_driver_sql(self, ddl): self.ddl.append(ddl)
        def execute(self, query, parameters=None):
            if str(query).startswith('INSERT'): self.digest = parameters['digest']
            return SimpleNamespace(scalar_one_or_none=lambda: self.digest)
    connection = Connection()
    schema_startup._client_machine_schema(connection)
    schema_startup._client_machine_schema(connection)
    assert len(connection.ddl) == 1
    assert 'FORCE ROW LEVEL SECURITY' in connection.ddl[0]
    with pytest.raises(ValueError, match='identity differs'):
        schema_startup._client_machine_schema(Connection('drift'))
    _assert_owner_migration_file('0022.sql')


def test_safety_retention_schema_installs_once_and_rejects_drift(monkeypatch):
    import os
    from types import SimpleNamespace

    if owner_schema := os.environ.get('HYPERMESH_TEST_OWNER_SCHEMA'):
        monkeypatch.setenv('HYPERMESH_OWNER_SCHEMA_FILE', owner_schema)

    class Connection:
        def __init__(self, digest=None): self.digest, self.ddl = digest, []
        def exec_driver_sql(self, ddl): self.ddl.append(ddl)
        def execute(self, query, parameters=None):
            if str(query).startswith('INSERT'): self.digest = parameters['digest']
            return SimpleNamespace(scalar_one_or_none=lambda: self.digest)
    connection = Connection()
    schema_startup._safety_retention_schema(connection)
    schema_startup._safety_retention_schema(connection)
    assert len(connection.ddl) == 1
    assert 'ALTER POLICY safety_flag_retention_delete' in connection.ddl[0]
    with pytest.raises(ValueError, match='identity differs'):
        schema_startup._safety_retention_schema(Connection('drift'))
    _assert_owner_migration_file('0025.sql')


def test_current_schema_fixture_uses_supplied_owner_bundle(monkeypatch, tmp_path):
    from current_schema import migration_sql
    monkeypatch.setenv('HYPERMESH_TEST_OWNER_SCHEMA', str(tmp_path / '0001.sql'))
    (tmp_path / '0025.sql').write_text('-- supplied owner migration')
    assert migration_sql('0025.sql') == '-- supplied owner migration'
    (tmp_path / '0025.sql').unlink()
    with pytest.raises(FileNotFoundError):
        migration_sql('0025.sql')


def test_software_control_schema_installs_once_and_rejects_drift(monkeypatch):
    import hashlib
    import os
    from types import SimpleNamespace
    from hypermesh_service.owner_version import bundle_path

    if owner_schema := os.environ.get('HYPERMESH_TEST_OWNER_SCHEMA'):
        monkeypatch.setenv('HYPERMESH_OWNER_SCHEMA_FILE', owner_schema)
    legacy_ddl = bundle_path().with_name('0026.sql').read_text()
    legacy_digest = hashlib.sha256(legacy_ddl.encode()).hexdigest()
    corrected = bundle_path().with_name('0028.sql').read_text()
    corrected_digest = hashlib.sha256(corrected.encode()).hexdigest()

    class Connection:
        def __init__(self, *, legacy=None, corrected=None, existing=False):
            self.legacy = legacy
            self.corrected = corrected
            self.existing = existing
            self.ddl = []

        def scalar(self, query):
            assert 'current_schema()' in str(query)
            return self.existing

        def exec_driver_sql(self, ddl):
            self.ddl.append(ddl)
            self.existing = True

        def execute(self, query, parameters=None):
            statement = str(query)
            if statement.startswith('INSERT'):
                if "'host_software_control'" in statement:
                    self.legacy = parameters['digest']
                else:
                    assert "'host_software_control_owner_schema'" in statement
                    self.corrected = parameters['digest']
            value = self.legacy if "'host_software_control'" in statement else self.corrected
            return SimpleNamespace(scalar_one_or_none=lambda: value)

    for legacy in (None, legacy_digest):
        connection = Connection(legacy=legacy, existing=legacy is not None)
        schema_startup._software_control_schema(connection)
        schema_startup._software_control_schema(connection)
        assert connection.ddl == [corrected]
        assert connection.legacy == legacy_digest
        assert connection.corrected == corrected_digest

    from psycopg._queries import _query2pg_nocache

    migration_bytes = corrected.encode()
    assert _query2pg_nocache(migration_bytes, 'utf-8')[0] == migration_bytes
    assert 'REFERENCES tenants' in legacy_ddl
    assert 'REFERENCES tenants' not in corrected
    assert 'FORCE ROW LEVEL SECURITY' in corrected
    assert 'CREATE UNIQUE INDEX ix_hm_software_pending' in corrected
    assert 'DROP CONSTRAINT hypermesh_software_commands_tenant_id_fkey' in corrected
    for connection in (Connection(legacy='drift'), Connection(corrected='drift'),
                       Connection(existing=True), Connection(legacy=legacy_digest),
                       Connection(corrected=corrected_digest)):
        with pytest.raises(ValueError, match='identity differs'):
            schema_startup._software_control_schema(connection)
        assert connection.ddl == []
    _assert_owner_migration_file('0026.sql')
    _assert_owner_migration_file('0028.sql')


def test_sustained_schema_installs_once_and_rejects_drift(monkeypatch):
    import os
    if owner_schema := os.environ.get('HYPERMESH_TEST_OWNER_SCHEMA'):
        monkeypatch.setenv('HYPERMESH_OWNER_SCHEMA_FILE', owner_schema)
    from types import SimpleNamespace
    class Connection:
        def __init__(self, digest=None): self.digest, self.ddl = digest, []
        def exec_driver_sql(self, ddl): self.ddl.append(ddl)
        def execute(self, query, parameters=None):
            if str(query).startswith('INSERT'): self.digest = parameters['digest']
            return SimpleNamespace(scalar_one_or_none=lambda: self.digest)
    connection = Connection()
    schema_startup._sustained_certification_schema(connection)
    schema_startup._sustained_certification_schema(connection)
    assert len(connection.ddl) == 1
    assert 'certification_protocols' in connection.ddl[0]
    with pytest.raises(ValueError, match='identity differs'):
        schema_startup._sustained_certification_schema(Connection('drift'))
    _assert_owner_migration_file('0027.sql')


def test_current_schema_emits_model_tables_and_columns_once(monkeypatch):
    from contextlib import contextmanager
    from sqlalchemy import create_mock_engine
    import current_schema
    statements = []
    engine = create_mock_engine('postgresql://', lambda ddl, *a, **kw:
        statements.append(str(ddl.compile(dialect=engine.dialect))))
    @contextmanager
    def begin():
        yield engine
    engine.begin = begin
    engine.dispose = lambda: None
    engine.exec_driver_sql = statements.append
    monkeypatch.setattr(current_schema, 'create_engine', lambda _: engine)
    current_schema.create_current_schema('postgresql://fixture-only')
    creates = [sql for sql in statements if 'CREATE TABLE hypermesh_software_commands' in sql]
    assert len(creates) == 1
    assert 'expected_sha256' in creates[0] and 'target_sha256' in creates[0]
    assert sum('CREATE UNIQUE INDEX ix_hm_software_pending' in sql for sql in statements) == 1
    assert any('ALTER TABLE hypermesh_software_commands FORCE ROW LEVEL SECURITY' in sql for sql in statements)

    import re
    created_tables = []
    for sql in statements:
        created_tables.extend(re.findall(r'CREATE TABLE\s+(\w+)', sql, re.I))
        assert not re.search(r'ALTER TABLE\s+\w+\s+ADD\s+(?:COLUMN\s+)?', sql, re.I)
    assert len(created_tables) == len(set(created_tables))
    health = next(sql for sql in statements if 'CREATE TABLE hypermesh_device_health' in sql)
    assert health.count('certification_protocols') == 1
    assert any('CREATE FUNCTION safety_flag_delete_after' in sql for sql in statements)


def test_required_protocol_schema_installs_once_and_rejects_drift(monkeypatch):
    import os
    from types import SimpleNamespace
    if owner_schema := os.environ.get('HYPERMESH_TEST_OWNER_SCHEMA'):
        monkeypatch.setenv('HYPERMESH_OWNER_SCHEMA_FILE', owner_schema)
    class Connection:
        def __init__(self, digest=None): self.digest, self.ddl = digest, []
        def exec_driver_sql(self, ddl): self.ddl.append(ddl)
        def execute(self, query, parameters=None):
            if str(query).startswith('INSERT'): self.digest = parameters['digest']
            return SimpleNamespace(scalar_one_or_none=lambda: self.digest)
    connection = Connection()
    schema_startup._certification_protocol_schema(connection)
    schema_startup._certification_protocol_schema(connection)
    assert len(connection.ddl) == 1
    assert 'ADD COLUMN required_certification_protocol' in connection.ddl[0]
    with pytest.raises(ValueError, match='identity differs'):
        schema_startup._certification_protocol_schema(Connection('drift'))
    _assert_owner_migration_file('0029.sql')


def test_benchmark_claim_schema(monkeypatch):
    import os
    from types import SimpleNamespace
    if owner_schema := os.environ.get('HYPERMESH_TEST_OWNER_SCHEMA'):
        monkeypatch.setenv('HYPERMESH_OWNER_SCHEMA_FILE', owner_schema)
    class Connection:
        def __init__(self, digest=None): self.digest, self.ddl = digest, []
        def exec_driver_sql(self, ddl): self.ddl.append(ddl)
        def execute(self, query, parameters=None):
            if str(query).startswith('INSERT'): self.digest = parameters['digest']
            return SimpleNamespace(scalar_one_or_none=lambda: self.digest)
    connection = Connection()
    schema_startup._benchmark_claim_schema(connection)
    schema_startup._benchmark_claim_schema(connection)
    assert len(connection.ddl) == 1
    assert 'ADD COLUMN agent_claim_id' in connection.ddl[0]
    with pytest.raises(ValueError, match='identity differs'):
        schema_startup._benchmark_claim_schema(Connection('drift'))
    _assert_owner_migration_file('0030.sql')



def test_shape_schema_uses_the_isolated_plane_owner(monkeypatch):
    import os
    from types import SimpleNamespace
    if owner_schema := os.environ.get("HYPERMESH_TEST_OWNER_SCHEMA"):
        monkeypatch.setenv("HYPERMESH_OWNER_SCHEMA_FILE", owner_schema)

    import hashlib

    class Connection:
        def __init__(self, markers=None):
            self.markers = markers or {}
            self.ddl = []

        def exec_driver_sql(self, ddl):
            self.ddl.append(ddl)

        def execute(self, query, parameters=None):
            name = str(query).split("'")[1]
            if str(query).startswith("INSERT"):
                self.markers[name] = parameters["digest"]
            return SimpleNamespace(scalar_one_or_none=lambda: self.markers.get(name))

    legacy_digest = "651b7468dc5d5ab4d234345a42c305e3e325fd61ef80a7fd71c94bd938ba0e0e"
    connection = Connection()
    schema_startup._certification_shape_schema(connection)
    schema_startup._certification_shape_schema(connection)
    assert len(connection.ddl) == 1
    assert "REFERENCES tenants" not in connection.ddl[0]
    assert "FORCE ROW LEVEL SECURITY" in connection.ddl[0]
    assert connection.markers == {
        "certification_shape": legacy_digest,
        "certification_shape_owner_schema": hashlib.sha256(connection.ddl[0].encode()).hexdigest(),
    }
    previous = Connection({"certification_shape": legacy_digest})
    schema_startup._certification_shape_schema(previous)
    assert not previous.ddl
    assert previous.markers == {"certification_shape": legacy_digest}

    connection.markers["certification_shape_owner_schema"] = "unexpected"
    with pytest.raises(ValueError, match="migration identity differs"):
        schema_startup._certification_shape_schema(connection)


def test_sea_fixture_requires_explicit_test_configuration(monkeypatch):
    monkeypatch.delenv("PLANE_TEST_S3RCH_TENANT_NAME", raising=False)
    schema_startup.ensure_s3rch_test_tenant(None)
    monkeypatch.setenv("PLANE_TEST_S3RCH_TENANT_NAME", "s3r.ch TEST")
    monkeypatch.setenv("SEA_ENROLLMENT_TENANT_ID", "other")
    with pytest.raises(ValueError, match="Invalid"):
        schema_startup.ensure_s3rch_test_tenant(None)
    monkeypatch.setenv("SEA_ENROLLMENT_TENANT_ID", "afee9b29-1706-5590-bbbf-e58df8945ac0")
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "production")
    with pytest.raises(ValueError, match="Invalid"):
        schema_startup.ensure_s3rch_test_tenant(None)


def test_marketplace_requires_test_fixture_issuer_and_database(monkeypatch):
    from hypermesh_service import marketplace_fixture as fixture
    from hypermesh_service.startup_lease import ISSUER
    from sqlalchemy.engine import make_url
    from types import SimpleNamespace

    url = "postgresql+psycopg://plane_runtime:fixture@postgres:5432/plane"
    engine = SimpleNamespace(url=make_url(url))
    calls = []
    def record(db, *, payer, control, prepare_network):
        assert prepare_network is True
        calls.append((db, payer, control))

    monkeypatch.setattr(fixture, "reconcile", record)
    monkeypatch.delenv("PLANE_TEST_PRIMARY_PAYER", raising=False)
    monkeypatch.delenv("PLANE_TEST_MARKETPLACE_FIXTURE", raising=False)
    fixture.ensure(engine)
    assert not calls
    monkeypatch.delenv("HYPERMESH_DEPLOYMENT_TIER", raising=False)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("KEYCLOAK_ISSUER", ISSUER)
    monkeypatch.setenv("PLANE_TEST_MARKETPLACE_FIXTURE", fixture.TENANT + "," + fixture.PRIMARY)
    fixture.ensure(engine)
    for key, value in (("HYPERMESH_DEPLOYMENT_TIER", "production"), ("KEYCLOAK_ISSUER", "other"),
                       ("DATABASE_URL", url + "2"), ("PLANE_TEST_MARKETPLACE_FIXTURE", "other")):
        with monkeypatch.context() as scoped:
            scoped.setenv(key, value)
            with pytest.raises(ValueError):
                fixture.ensure(engine)
    monkeypatch.setenv("PLANE_TEST_PRIMARY_PAYER", fixture.PAYER)
    fixture.ensure(engine)
    monkeypatch.setenv("PLANE_TEST_PRIMARY_PAYER", "unrelated")
    with pytest.raises(ValueError):
        fixture.ensure(engine)
    monkeypatch.delenv("PLANE_TEST_PRIMARY_PAYER")
    monkeypatch.setenv("PLANE_TEST_GATEWAY_CONTROL", fixture.TENANT + "," + fixture.PRIMARY)
    with pytest.raises(ValueError, match="Gateway control"):
        fixture.ensure(engine)
    monkeypatch.setenv("PLANE_TEST_GATEWAY_CONTROL", fixture.CONTROL + "," + fixture.CONTROL_ORG)
    fixture.ensure(engine)
    assert calls == [(engine, None, False), (engine, fixture.PAYER, False), (engine, None, True)]
