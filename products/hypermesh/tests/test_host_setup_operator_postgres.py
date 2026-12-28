"""Exercise the operator transaction against an isolated CI owner schema."""
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

from hypermesh_service import host_setup_operator as operator
from hypermesh_service.marketplace_fixture import reconcile

pytestmark = pytest.mark.integration


@pytest.fixture
def owner(postgres_sync_url):
    schema = "host_operator_" + uuid4().hex
    engine = create_engine(postgres_sync_url, isolation_level="SERIALIZABLE",
                           connect_args={"options": f"-csearch_path={schema}"})
    folder = Path(operator.__file__).parent / "migrations"
    params = dict(person=uuid4(), tenant=operator.TENANT, subject=operator.HOST_SUBJECT,
                  email=operator.EMAIL, org=operator.PRIMARY, ban=uuid4())
    try:
        with engine.begin() as db:
            db.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            db.exec_driver_sql((folder / "0053.sql").read_text())
            db.exec_driver_sql((folder / "0001.sql").read_text().split("CREATE TABLE hypermesh_auditor_tickets")[0])
        reconcile(engine)
        with engine.begin() as db:
            db.execute(text("""
                INSERT INTO users(id,tenant_id,keycloak_sub,email,first_name,last_name,gender,is_active)
                VALUES (:person,:tenant,:subject,:email,'TEST','Owner','unknown',true)
            """), params)
        yield engine, params
    finally:
        with engine.begin() as db:
            db.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        engine.dispose()


def test_minimal_assignment_and_repeat(owner):
    engine, params = owner
    for _ in range(2):
        with engine.begin() as db:
            operator._assign(db)
            assert db.execute(text("SELECT keycloak_sub, organization_id FROM host_organization_bindings")).one() == (
                params["subject"], params["org"])
            assert db.execute(text("SELECT user_id, role, can_purchase, active FROM identity_org_memberships")).one() == (
                params["person"], "member", False, True)
            assert db.execute(text("""
                SELECT m.user_id, g.name, r.permissions FROM user_group_memberships m
                JOIN groups g ON g.id=m.group_id JOIN roles r ON r.id=g.role_id
            """)).one() == (params["person"], "Host", [])
            assert db.execute(text("SELECT id, role_id FROM users")).one() == (params["person"], None)


@pytest.mark.parametrize("change", [
    "DELETE FROM users",
    "UPDATE tenants SET is_active=false",
    "UPDATE users SET is_active=false",
    "UPDATE users SET deleted_at=now()",
    "UPDATE users SET email='another@example.org'",
    "UPDATE users SET keycloak_sub='another'",
    "INSERT INTO identity_retirements VALUES (:subject,now())",
    "INSERT INTO host_organization_bindings(tenant_id,keycloak_sub,organization_id) VALUES (:tenant,'other',:org)",
    "INSERT INTO identity_org_memberships VALUES (:tenant,:org,:person,'member',false,false)",
    """INSERT INTO operator_bans(id,tenant_id,subject_kind,subject_id,reason,created_by,created_at)
       VALUES (:ban,:tenant,'user',:person,'hold','test',now())""",
    """INSERT INTO operator_bans(id,tenant_id,subject_kind,subject_id,reason,created_by,created_at)
       VALUES (:ban,:tenant,'user',CAST(:subject AS uuid),'hold','test',now())""",
])
def test_refuse_conflicting_or_unavailable_owner(owner, change):
    engine, params = owner
    with engine.begin() as db:
        db.execute(text(change), params)
    with pytest.raises(ValueError), engine.begin() as db:
        operator._assign(db)
    with engine.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM user_group_memberships")) == 0


def test_proposed_group_ban(owner):
    engine, params = owner
    with engine.begin() as db:
        operator._assign(db)
        db.execute(text("DELETE FROM user_group_memberships"))
        db.execute(text("""
            INSERT INTO operator_bans(id,tenant_id,subject_kind,subject_id,reason,created_by,created_at)
            SELECT :ban,:tenant,'group',id,'hold','test',now() FROM groups
        """), params)
    with pytest.raises(ValueError), engine.begin() as db:
        operator._assign(db)


@pytest.mark.parametrize("fresh", [False, True])
def test_fixture_rebuild_preserves_existing_identity_and_revocation(owner, fresh):
    engine, params = owner
    if fresh:
        with engine.begin() as db:
            db.execute(text("DELETE FROM users"))
    for _ in range(2):
        operator.reconcile_owner(engine)
    with engine.begin() as db:
        person = operator.UUID(operator.HOST_SUBJECT) if fresh else params["person"]
        assert db.execute(text("SELECT id FROM users")).scalar_one() == person
        assert db.execute(text("SELECT user_id FROM user_group_memberships")).scalar_one() == person
        assert db.execute(text("SELECT can_purchase FROM identity_org_memberships")).scalar_one() is False
        db.execute(text("DELETE FROM user_group_memberships"))
    with pytest.raises(ValueError, match="Incomplete"):
        operator.reconcile_owner(engine)
    with engine.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM user_group_memberships")) == 0
