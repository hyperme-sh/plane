"""Fixed TEST marketplace prerequisite for operator-led Host enrollment."""
import json
from uuid import UUID, uuid5
import os

from sqlalchemy import text

from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID
from hypermesh_service.startup_lease import database

TENANT = "8f8e8d8c-7b6a-4a59-8c3d-2e1f0a9b8c7d"
CONTROL = "dc0c18ce-4f02-5cf7-9a0b-240d465d1ce9"
CONTROL_SUBJECT = "b24cd3a7-1c56-5504-8f67-6aa93f6f21e4"
CONTROL_EMAIL = "brokered-startup-nightly-gateway-control@startup-nightly.invalid"
CONTROL_ORG = "d7413821-719a-56e3-a95c-cd7abf4ee8be"
PAYER = "305c5037-e850-5069-a782-b65ff6320d80"
USAGE_COMMITMENT = "eac34891-0f81-4c04-9247-ebd5b9ad1c60"
PRIMARY = "6e5ea9b8-0a17-56a2-8b33-ef4797ca2b04"
OBLIGATION_LEASES = "cfc8d7e7-3fde-5e2a-abf4-197510a7d523,fe586d2b-efb7-5621-816b-71b7ffdac3fd"


def ensure(engine):
    fixture = os.environ.get("PLANE_TEST_MARKETPLACE_FIXTURE")
    if fixture is None:
        return
    owner = os.environ.get("PLANE_TEST_HOST_OWNER")
    if owner is not None:
        from hypermesh_service.startup_capacity import HOST_SUBJECT
        if owner != HOST_SUBJECT:
            raise ValueError("Unexpected TEST host owner")
    _prepare_marketplace(engine, fixture)
    if owner is not None:
        from hypermesh_service.host_setup_operator import reconcile_owner
        reconcile_owner(engine)


def _prepare_marketplace(engine, fixture):
    if fixture != TENANT + "," + PRIMARY or str(MARKETPLACE_TENANT_ID) != TENANT:
        raise ValueError("Unexpected TEST marketplace fixture")
    # The tier overlay arrives with the optional startup consumers. Require
    # the exact TEST issuer and Compose database even before activation.
    env = {"HYPERMESH_DEPLOYMENT_TIER": "test", **os.environ}
    if database(env) != engine.url:
        raise ValueError("Unexpected TEST marketplace database")
    control = os.environ.get("PLANE_TEST_GATEWAY_CONTROL")
    if control is not None and control != CONTROL + "," + CONTROL_ORG:
        raise ValueError("Unexpected TEST Gateway control")
    subject = os.environ.get("PLANE_TEST_GATEWAY_CONTROL_SUBJECT")
    if subject is not None and (not control or subject != CONTROL_SUBJECT):
        raise ValueError("Unexpected TEST Gateway control subject")
    payer = os.environ.get("PLANE_TEST_PRIMARY_PAYER")
    if payer is not None and payer != PAYER:
        raise ValueError("Unexpected TEST primary payer")
    commitment = os.environ.get("PLANE_TEST_USAGE_COMMITMENT")
    leases = os.environ.get("PLANE_TEST_OBLIGATION_LEASES")
    if leases is not None and (leases != OBLIGATION_LEASES or not commitment):
        raise ValueError("Unexpected TEST obligation leases")
    if commitment is not None:
        if commitment != USAGE_COMMITMENT or payer != PAYER:
            raise ValueError("Unexpected TEST usage commitment")
        reconcile(engine, payer=payer, commitment=commitment, control=control is not None,
                  prepare_network=True, obligations=leases is not None)
    else:
        reconcile(engine, payer=payer, control=control is not None, prepare_network=True)


def reconcile(engine, *, payer=None, commitment=None, control=False, prepare_network=False, obligations=False):
    params = dict(tenant=TENANT, name="hyperme.sh TEST", org=PRIMARY, legal="Primary TEST organization")
    with engine.begin() as db:
        if control:
            ensure_organization(db, dict(tenant=CONTROL, name="Gateway control TEST", org=CONTROL_ORG,
                                         legal="Gateway control TEST organization"))
            if os.getenv("PLANE_TEST_GATEWAY_CONTROL_SUBJECT") == CONTROL_SUBJECT:
                prepare_control(db)
        # Restore marketplace scope before any payer or usage work.
        ensure_organization(db, params)
        if prepare_network:
            ensure_marketplace_network(db)
        if payer is not None:
            if prepare_payer(db, params) and commitment:
                prepare_usage(db, commitment)
                if obligations:
                    prepare_obligations(db)


def ensure_marketplace_network(db):
    # ensure_organization has already selected the marketplace tenant for RLS.
    db.execute(text("SELECT set_config('app.current_network_id', 'hyperme.sh', true)"))
    db.execute(text("""
        INSERT INTO authority_networks (id, enabled) VALUES ('hyperme.sh', true)
        ON CONFLICT DO NOTHING
    """))
    db.execute(text("""
        INSERT INTO authority_tenants (tenant_id, network_id) VALUES (:tenant, 'hyperme.sh')
        ON CONFLICT DO NOTHING
    """), {"tenant": TENANT})
    if not db.scalar(text("""
        SELECT n.enabled FROM authority_tenants t JOIN authority_networks n ON n.id=t.network_id
        WHERE t.tenant_id=:tenant AND n.id='hyperme.sh' FOR SHARE
    """), {"tenant": TENANT}):
        raise ValueError("Conflicting or disabled TEST marketplace network")


def ensure_organization(db, params):
    db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), params)
    db.execute(text("""
        INSERT INTO tenants (id, name, is_active) VALUES (:tenant, :name, true)
        ON CONFLICT DO NOTHING
    """), params)
    if not db.scalar(text("""
        SELECT is_active FROM tenants WHERE id=:tenant AND name=:name FOR SHARE
    """), params):
        raise ValueError("Conflicting or inactive TEST fixture tenant")
    db.execute(text("""
        INSERT INTO organizations (id, tenant_id, legal_name) VALUES (:org, :tenant, :legal)
        ON CONFLICT DO NOTHING
    """), params)
    if not db.scalar(text("""
        SELECT 1 FROM organizations WHERE tenant_id=:tenant AND id=:org AND legal_name=:legal FOR SHARE
    """), params):
        raise ValueError("Conflicting TEST fixture organization")


def prepare_payer(db, params):
    """Create the catalog pair atomically, never regrant a revoked membership."""
    values = dict(params, payer_id=PAYER, payer=PAYER, email="renter@test.hyperme.sh")
    if db.scalar(text("""
        SELECT EXISTS(SELECT 1 FROM identity_retirements WHERE subject=:payer)
            OR EXISTS(SELECT 1 FROM account_lifecycles WHERE subject=:payer)
    """), values):
        return
    created = db.scalar(text("""
        INSERT INTO users(id, tenant_id, keycloak_sub, first_name, last_name, email, gender, is_active)
        VALUES (CAST(:payer_id AS uuid), :tenant, :payer, 'TEST', 'Payer', :email, 'unknown', true)
        ON CONFLICT DO NOTHING RETURNING id
    """), values)
    if created:
        db.execute(text("""
            INSERT INTO identity_org_memberships(tenant_id, organization_id, user_id, role, can_purchase, active)
            VALUES (:tenant, :org, CAST(:payer_id AS uuid), 'member', true, true)
        """), values)
    elif not db.scalar(text("""
        SELECT 1 FROM users WHERE tenant_id=:tenant AND id=CAST(:payer_id AS uuid)
          AND keycloak_sub=:payer AND email=:email AND role_id IS NULL
    """), values):
        raise ValueError("Conflicting TEST primary payer")
    return True


def prepare_usage(db, commitment):
    """Prepare one non-provider record for the declared TEST payer."""
    params = dict(id=commitment, tenant=TENANT, payer=PAYER, owner=PAYER)
    db.execute(text("""
        INSERT INTO billing_records
          (id, tenant_id, scope, actor, user_id, payment_type, currency, amount, status, metadata)
        VALUES (:id, :tenant, 'commitment', 'user', CAST(:owner AS uuid), 'test_internal',
                'usd', 0, 'recorded', jsonb_build_object('actor_sub', CAST(:payer AS text)))
        ON CONFLICT DO NOTHING
    """), params)
    if not db.scalar(text("""
        SELECT 1 FROM billing_records WHERE id=:id AND tenant_id=:tenant
          AND user_id=CAST(:owner AS uuid) AND scope='commitment' AND actor='user'
          AND payment_type='test_internal' AND currency='usd' AND amount=0 AND status='recorded'
          AND customer_reference IS NULL AND subscription_reference IS NULL
          AND metadata=jsonb_build_object('actor_sub', CAST(:payer AS text)) FOR SHARE
    """), params):
        raise ValueError("Conflicting TEST usage commitment")


def control_enabled():
    return (os.getenv("PLANE_TEST_GATEWAY_CONTROL") == CONTROL + "," + CONTROL_ORG
            and os.getenv("PLANE_TEST_GATEWAY_CONTROL_SUBJECT") == CONTROL_SUBJECT
            and os.getenv("PLANE_TEST_MARKETPLACE_FIXTURE") == TENANT + "," + PRIMARY)


def control_values():
    return dict(tenant=CONTROL, org=CONTROL_ORG, subject=CONTROL_SUBJECT, email=CONTROL_EMAIL)


def prepare_control(db):
    values = control_values()
    created = db.scalar(text("""
        INSERT INTO users(id, tenant_id, keycloak_sub, first_name, last_name, email, gender, is_active)
        SELECT CAST(:subject_id AS uuid), CAST(:tenant AS uuid), CAST(:subject AS text),
               'Gateway', 'Control', :email, 'unknown', true
        WHERE NOT EXISTS (SELECT 1 FROM identity_retirements WHERE subject=:subject)
          AND NOT EXISTS (SELECT 1 FROM account_lifecycles WHERE subject=:subject)
        ON CONFLICT DO NOTHING RETURNING id
    """), dict(values, subject_id=CONTROL_SUBJECT))
    if created:
        db.execute(text("""
            INSERT INTO identity_org_memberships(tenant_id, organization_id, user_id, role, can_purchase, active)
            VALUES (:tenant, :org, :uid, 'member', false, true)
        """), dict(values, uid=created))


def current_control(db):
    return bool(db.scalar(text("""
        SELECT 1 FROM tenants t JOIN users u ON u.tenant_id=t.id
        JOIN identity_org_memberships m ON m.tenant_id=t.id AND m.user_id=u.id
        JOIN organizations o ON o.tenant_id=t.id AND o.id=m.organization_id
        WHERE t.id=:tenant AND t.is_active AND t.name='Gateway control TEST'
          AND u.id=CAST(:uid AS uuid) AND u.keycloak_sub=:subject AND u.email=:email
          AND u.is_active AND u.deleted_at IS NULL AND u.role_id IS NULL
          AND m.active AND m.role='member' AND NOT m.can_purchase
          AND o.id=:org AND o.legal_name='Gateway control TEST organization'
          AND NOT EXISTS (SELECT 1 FROM identity_retirements WHERE subject=:subject)
          AND NOT EXISTS (SELECT 1 FROM account_lifecycles WHERE subject=:subject)
          AND NOT EXISTS (SELECT 1 FROM user_group_memberships WHERE tenant_id=t.id AND user_id=u.id)
          AND NOT EXISTS (SELECT 1 FROM operator_bans WHERE tenant_id=t.id AND lifted_at IS NULL
                          AND subject_kind='user' AND subject_id=u.id)
    """), dict(control_values(), uid=CONTROL_SUBJECT)))


def prepare_obligations(db):
    """Record zero-value TEST history without creating transfers or payable leases."""
    for rail, lease in zip(("usd", "usdc"), OBLIGATION_LEASES.split(","), strict=True):
        params = dict(
            tenant=UUID(TENANT), payer=UUID(PAYER), org=UUID(PRIMARY), lease=UUID(lease),
            billing=uuid5(UUID(lease), "billing"), event=uuid5(UUID(lease), "source"),
            rail=rail, wallet=None if rail == "usd" else "unregistered",
            atoms=None if rail == "usd" else 0,
            meta=json.dumps(dict(lease_id=lease, organization_id=PRIMARY, actor_sub=PAYER, test=True)),
        )
        created = db.execute(text("""
            INSERT INTO billing_records
                (id, tenant_id, scope, actor, user_id, payment_type, currency, amount, status, metadata)
            VALUES (:billing,:tenant,'lease','user',:payer,'test_internal','usd',0,'recorded',CAST(:meta AS jsonb))
            ON CONFLICT (id) DO NOTHING RETURNING id
        """), params).scalar()
        if created:
            db.execute(text("""
                INSERT INTO payment_allocations
                    (tenant_id,lease_id,billing_record_id,host_org_id,host_wallet,kind,gross_cents,
                     processing_fee_cents,platform_take_cents,take_bps,net_cents,net_usdc_atoms,refunded,payout_rail)
                VALUES (:tenant,:lease,:billing,:org,:wallet,'p1_hardware',0,0,0,0,0,:atoms,false,:rail)
            """), params)
            db.execute(text("""
                INSERT INTO payment_obligations
                    (tenant_id,lease_id,billing_record_id,host_org_id,host_wallet,kind,gross_cents,
                     take_bps,net_cents,net_usdc_atoms,source_event_id,observed_at,payout_rail)
                VALUES (:tenant,:lease,:billing,:org,:wallet,'p1_hardware',0,0,0,:atoms,:event,now(),:rail)
            """), params)
        if not db.execute(text("""
            SELECT 1 FROM payment_obligations o
            JOIN payment_allocations a USING (tenant_id,lease_id,billing_record_id,host_org_id,kind,
                                               gross_cents,take_bps,net_cents,payout_rail)
            JOIN billing_records b ON b.tenant_id=o.tenant_id AND b.id=o.billing_record_id
            WHERE o.tenant_id=:tenant AND o.lease_id=:lease AND o.billing_record_id=:billing
              AND o.host_org_id=:org AND o.source_event_id=:event AND o.payout_rail=:rail
              AND o.kind='p1_hardware' AND o.gross_cents=0 AND o.take_bps=0 AND o.net_cents=0
              AND o.host_wallet IS NOT DISTINCT FROM :wallet AND o.net_usdc_atoms IS NOT DISTINCT FROM :atoms
              AND a.host_wallet IS NOT DISTINCT FROM o.host_wallet
              AND a.net_usdc_atoms IS NOT DISTINCT FROM o.net_usdc_atoms AND NOT a.refunded
              AND b.scope='lease' AND b.actor='user' AND b.user_id=:payer AND b.payment_type='test_internal'
              AND b.currency='usd' AND b.amount=0 AND b.status='recorded' AND b.metadata=CAST(:meta AS jsonb)
              AND b.customer_reference IS NULL AND b.subscription_reference IS NULL AND b.checkout_reference IS NULL
            FOR SHARE OF b,a,o
        """), params).scalar():
            raise ValueError("Conflicting TEST obligation")
