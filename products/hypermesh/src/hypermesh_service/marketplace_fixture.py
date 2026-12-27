"""Fixed TEST marketplace prerequisite for operator-led Host enrollment."""
import os

from sqlalchemy import text

from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID
from hypermesh_service.startup_lease import database

TENANT = "8f8e8d8c-7b6a-4a59-8c3d-2e1f0a9b8c7d"
PRIMARY = "6e5ea9b8-0a17-56a2-8b33-ef4797ca2b04"


def ensure(engine):
    fixture = os.environ.get("PLANE_TEST_MARKETPLACE_FIXTURE")
    if fixture is None:
        return
    if fixture != TENANT + "," + PRIMARY or str(MARKETPLACE_TENANT_ID) != TENANT:
        raise ValueError("Unexpected TEST marketplace fixture")
    # The tier overlay arrives with the optional startup consumers. Require
    # the exact TEST issuer and Compose database even before activation.
    env = {"HYPERMESH_DEPLOYMENT_TIER": "test", **os.environ}
    if database(env) != engine.url:
        raise ValueError("Unexpected TEST marketplace database")
    reconcile(engine)


def reconcile(engine):
    params = dict(tenant=TENANT, name="hyperme.sh TEST", org=PRIMARY, legal="Primary TEST organization")
    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), params)
        db.execute(text("""
            INSERT INTO tenants (id, name, is_active) VALUES (:tenant, :name, true)
            ON CONFLICT DO NOTHING
        """), params)
        if not db.scalar(text("""
            SELECT is_active FROM tenants WHERE id=:tenant AND name=:name FOR SHARE
        """), params):
            raise ValueError("Conflicting or inactive TEST marketplace tenant")
        db.execute(text("""
            INSERT INTO organizations (id, tenant_id, legal_name) VALUES (:org, :tenant, :legal)
            ON CONFLICT DO NOTHING
        """), params)
        if not db.scalar(text("""
            SELECT 1 FROM organizations WHERE tenant_id=:tenant AND id=:org AND legal_name=:legal FOR SHARE
        """), params):
            raise ValueError("Conflicting TEST primary organization")
