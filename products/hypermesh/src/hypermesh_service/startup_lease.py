"""Deployment-only preparation of the isolated TEST renter's lease history."""
import json
import os
import re
import sys
from uuid import UUID, uuid5

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID

TENANT = UUID("5554b4d4-13c6-56d8-82b5-8502cb6fa20f")
OWNER = UUID("994162c8-c946-59c5-8850-004b0dbe6e18")
ORG = uuid5(TENANT, "startup-nightly-organization:hyperme.sh")
LEASE = uuid5(TENANT, "startup-nightly-lease:hyperme.sh")
ISSUER = "https://auth.test.hyperme.sh/realms/controlplane"


def database(env):
    if env.get("HYPERMESH_DEPLOYMENT_TIER") != "test" or env.get("KEYCLOAK_ISSUER") != ISSUER:
        raise ValueError("TEST deployment required")
    url = make_url(env["DATABASE_URL"])
    if (url.drivername, url.host, url.port, url.database, url.username, bool(url.query)) != (
        "postgresql+psycopg", "postgres", 5432, "plane", "plane_runtime", False
    ):
        raise ValueError("TEST Compose database required")
    return url


def reconcile(db, catalog, foreign):
    if catalog == foreign or not all(re.fullmatch(r"[A-Za-z0-9._-]{1,64}", item)
                                     for item in (catalog, foreign)):
        raise ValueError("Expected distinct catalog identifiers")
    scope = text("SELECT set_config('app.current_tenant_id',:scope,true)")
    db.execute(scope, {"scope": str(MARKETPLACE_TENANT_ID)})
    classes = dict(db.execute(text("""
        SELECT catalog_id, class_id FROM hypermesh_catalog
        WHERE tenant_id=:market AND catalog_id IN (:catalog,:foreign) FOR SHARE
    """), {"market": MARKETPLACE_TENANT_ID, "catalog": catalog, "foreign": foreign}).all())
    if set(classes) != {catalog, foreign}:
        raise ValueError("Missing catalog")
    db.execute(scope, {"scope": str(TENANT)})
    params = dict(tenant=TENANT, owner=OWNER, org=ORG, subject=str(OWNER),
                  lease=LEASE, catalog=catalog, hardware=classes[catalog])
    if not db.execute(text("""
        SELECT 1 FROM identity_org_memberships m
        JOIN tenants t ON t.id=m.tenant_id
        JOIN users u ON u.tenant_id=m.tenant_id AND u.id=m.user_id
        WHERE t.id=:tenant AND t.is_active AND m.active AND m.organization_id=:org
          AND u.id=:owner AND u.keycloak_sub=:subject AND u.is_active AND u.deleted_at IS NULL
        FOR SHARE
    """), params).scalar_one_or_none():
        raise ValueError("TEST owner unavailable")
    db.execute(text("""
        INSERT INTO hypermesh_leases
          (id,tenant_id,renter_user_id,renter_organization_id,catalog_id,class_id,
           kind,status,purpose,gateway_run_state,self_use,reserved_hours,token_count,
           loaded_hours,created_at,ended_at)
        VALUES (:lease,:tenant,:owner,:org,:catalog,:hardware,'p2_loaded_model',
                'ended','renter','cancelled',true,1,0,0,now(),now())
        ON CONFLICT (id) DO NOTHING
    """), params)
    if not matches_lease(db, params, check_catalog=True):
        raise ValueError("Conflicting lease")
    return dict(organization_id=str(ORG), lease_id=str(LEASE), catalog_id=catalog,
                foreign_catalog_id=foreign)


def matches_lease(db, params, *, check_catalog=False):
    match = " AND catalog_id=:catalog AND class_id=:hardware FOR SHARE" if check_catalog else " FOR SHARE"
    return db.execute(text("""
        SELECT 1 FROM hypermesh_leases
        WHERE id=:lease AND tenant_id=:tenant AND renter_user_id=:owner
          AND renter_organization_id=:org
          AND kind='p2_loaded_model' AND status='ended' AND purpose='renter'
          AND gateway_run_state='cancelled' AND self_use AND reserved_hours=1
          AND token_count=0 AND loaded_hours=0 AND created_at=ended_at
          AND device_id IS NULL AND host_org_id IS NULL AND billing_record_id IS NULL
          AND accounting_backend IS NULL AND NOT payment_test_credit_available AND accounting_ref IS NULL AND contract_id IS NULL AND checkout_url IS NULL
          AND gross_cents IS NULL AND payment_amount_atoms IS NULL
          AND financial_activity_at IS NULL AND activated_at IS NULL

    """ + match), params).scalar_one_or_none()


def main():
    try:
        engine = create_engine(database(os.environ), hide_parameters=True)
        with engine.begin() as db:
            result = reconcile(db, *sys.argv[1:])
    except Exception:
        raise SystemExit("TEST lease preparation refused") from None
    print(json.dumps(result))


if __name__ == "__main__":
    main()
