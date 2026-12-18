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
            for revision in range(52, 57):
                db.exec_driver_sql((root / f"{revision:04}.sql").read_text())
            db.exec_driver_sql("CREATE ROLE domain_fixture_reader NOLOGIN")
            db.exec_driver_sql("GRANT USAGE ON SCHEMA domain_fixture TO domain_fixture_reader")
            db.exec_driver_sql("GRANT SELECT ON storage_settings TO domain_fixture_reader")
            first, second = uuid4(), uuid4()
            for tenant in (first, second):
                db.execute(text("INSERT INTO tenants(id,name,is_active) VALUES (:id,:name,true)"),
                           {"id": tenant, "name": str(tenant)})
                db.execute(text("""INSERT INTO storage_settings(id,tenant_id,provider,is_enabled,updated_by_user_id)
                                   VALUES (:id,:tenant,'azure_blob',false,'oidc-subject')"""),
                           {"id": uuid4(), "tenant": tenant})
            db.exec_driver_sql("SET LOCAL ROLE domain_fixture_reader")
            assert db.scalar(text("SELECT count(*) FROM storage_settings")) == 0
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"),
                       {"tenant": str(first)})
            assert db.scalars(text("SELECT tenant_id FROM storage_settings")).all() == [first]
    finally:
        engine.dispose()


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="isolated PostgreSQL fixture required")
def test_decision_import():
    from sqlalchemy.exc import DBAPIError

    root = Path(__file__).resolve().parents[1]
    scripts = root / "scripts/cutover"
    migrations = root / "products/hypermesh/src/hypermesh_service/migrations"
    apply = (scripts / "import_decisions.sql").read_text()
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    try:
        with engine.connect() as db:
            db.exec_driver_sql("CREATE SCHEMA decision_fixture")
            db.exec_driver_sql("SET LOCAL search_path TO decision_fixture")
            for revision in (52, 53, 54):
                db.exec_driver_sql((migrations / f"{revision:04}.sql").read_text())
            db.exec_driver_sql((scripts / "stage_decisions.sql").read_text())
            db.exec_driver_sql("INSERT INTO decision_counts VALUES (1,1)")
            db.exec_driver_sql("INSERT INTO acl_decisions VALUES (repeat('a',64),42)")
            with pytest.raises(DBAPIError, match="Incomplete decision"), db.begin_nested():
                db.exec_driver_sql(apply)
            db.exec_driver_sql("""INSERT INTO auth_decisions VALUES
                (gen_random_uuid(), '00000000-0000-0000-0000-000000000000', repeat('b',64), now())""")
            db.exec_driver_sql(apply)
            db.exec_driver_sql(apply)
            db.exec_driver_sql("UPDATE acl_decisions SET consumed_at=43")
            db.exec_driver_sql("DELETE FROM auth_token_issuance")
            with pytest.raises(DBAPIError, match="Conflicting decision"), db.begin_nested():
                db.exec_driver_sql(apply)
            assert db.scalar(text("SELECT count(*) FROM auth_token_issuance")) == 0
            assert db.scalar(text("SELECT consumed_at FROM sociacl_checkpoint_requests")) == 42
    finally:
        engine.dispose()
