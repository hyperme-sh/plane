"""DDL contract against the isolated PostgreSQL fixture."""
import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="isolated PostgreSQL fixture required")
def test_plane_domain_ddl():
    root = Path(__file__).resolve().parents[1] / "products/hypermesh/src/hypermesh_service/migrations"
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    try:
        with engine.connect() as db:
            db.exec_driver_sql("CREATE SCHEMA domain_fixture")
            db.exec_driver_sql("SET LOCAL search_path TO domain_fixture")
            for revision in range(52, 62):
                db.exec_driver_sql((root / f"{revision:04}.sql").read_text())
            assert db.scalar(text("""SELECT count(*) FROM pg_class
                WHERE relnamespace = current_schema()::regnamespace AND relforcerowsecurity
                AND relrowsecurity AND relname IN ('storage_media_objects', 'storage_media_refs',
                    'storage_media_locations', 'storage_group_objects', 'storage_group_refs',
                    'storage_group_locations', 'stream_sessions', 'stream_policies',
                    'wire_policies', 'wire_reservations')""")) == 10
            db.exec_driver_sql("CREATE ROLE domain_fixture_reader NOLOGIN")
            db.exec_driver_sql("GRANT USAGE ON SCHEMA domain_fixture TO domain_fixture_reader")
            db.exec_driver_sql("GRANT SELECT ON storage_settings, status_probe_batches TO domain_fixture_reader")
            first, second = uuid4(), uuid4()
            for tenant in (first, second):
                db.execute(text("INSERT INTO tenants(id,name,is_active) VALUES (:id,:name,true)"),
                           {"id": tenant, "name": str(tenant)})
                db.execute(text("""INSERT INTO storage_settings(id,tenant_id,provider,is_enabled,updated_by_user_id)
                                   VALUES (:id,:tenant,'azure_blob',false,'oidc-subject')"""),
                           {"id": uuid4(), "tenant": tenant})
                db.execute(text("INSERT INTO status_probe_batches VALUES (:tenant, 1, now(), '{}')"),
                           {"tenant": tenant})
            db.exec_driver_sql("SET LOCAL ROLE domain_fixture_reader")
            assert db.scalar(text("SELECT count(*) FROM status_probe_batches")) == 0
            assert db.scalar(text("SELECT count(*) FROM storage_settings")) == 0
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"),
                       {"tenant": str(first)})
            assert db.scalars(text("SELECT tenant_id FROM storage_settings")).all() == [first]
            assert db.scalars(text("SELECT tenant_id FROM status_probe_batches")).all() == [first]
    finally:
        engine.dispose()


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="isolated PostgreSQL fixture required")
def test_storage_retention_and_isolation():
    from sqlalchemy.exc import DBAPIError

    root = Path(__file__).resolve().parents[1] / "products/hypermesh/src/hypermesh_service/migrations"
    engine = create_engine(os.environ["TEST_DATABASE_URL"], isolation_level="REPEATABLE READ")
    try:
        with engine.connect() as db:
            db.exec_driver_sql("CREATE SCHEMA retention_fixture")
            db.exec_driver_sql("SET LOCAL search_path TO retention_fixture")
            db.exec_driver_sql("CREATE TABLE tenants(id uuid PRIMARY KEY)")
            db.exec_driver_sql((root / "0058.sql").read_text())
            for command in ("DELETE FROM wire_reservations", "TRUNCATE wire_reservations",
                            "DELETE FROM stream_sessions", "TRUNCATE stream_sessions"):
                with pytest.raises(DBAPIError, match="charges cannot be removed"), db.begin_nested():
                    db.exec_driver_sql(command)
            with pytest.raises(DBAPIError, match="read committed isolation"), db.begin_nested():
                db.exec_driver_sql("INSERT INTO storage_media_objects DEFAULT VALUES")
    finally:
        engine.dispose()


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="isolated PostgreSQL fixture required")
def test_acl_history_source_isolation():
    from sqlalchemy.exc import DBAPIError

    root = Path(__file__).resolve().parents[1] / "products/hypermesh/src/hypermesh_service/migrations"
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    try:
        with engine.connect() as db:
            db.exec_driver_sql("CREATE SCHEMA history_fixture")
            db.exec_driver_sql("SET LOCAL search_path TO history_fixture")
            db.exec_driver_sql("CREATE TABLE tenants(id uuid PRIMARY KEY)")
            db.exec_driver_sql((root / "0059.sql").read_text())
            tenant, source, other = uuid4(), uuid4(), uuid4()
            db.execute(text("INSERT INTO tenants VALUES (:id)"), {"id": tenant})
            for identifier in (source, other):
                params = {"tenant": tenant, "source": identifier}
                db.execute(text("INSERT INTO acl_sources VALUES (:tenant,:source,1)"), params)
                db.execute(text("INSERT INTO acl_history_accounts VALUES (:tenant,:source,'same','genesis')"), params)
            db.exec_driver_sql("CREATE ROLE history_fixture_writer NOLOGIN")
            db.exec_driver_sql("GRANT USAGE ON SCHEMA history_fixture TO history_fixture_writer")
            db.exec_driver_sql("GRANT SELECT,INSERT ON acl_history_accounts TO history_fixture_writer")
            db.exec_driver_sql("SET LOCAL ROLE history_fixture_writer")
            db.execute(text("SELECT set_config('app.current_tenant_id',:id,true)"), {"id": str(tenant)})
            assert db.scalar(text("SELECT count(*) FROM acl_history_accounts")) == 0
            db.execute(text("SELECT set_config('app.acl_source_id',:id,true)"), {"id": str(source)})
            assert db.scalars(text("SELECT source_id FROM acl_history_accounts")).all() == [source]
            with pytest.raises(DBAPIError, match="row-level security"), db.begin_nested():
                db.execute(text("INSERT INTO acl_history_accounts VALUES (:tenant,:source,'new','data')"),
                           {"tenant": tenant, "source": other})
    finally:
        engine.dispose()
