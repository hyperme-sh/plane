"""Install Plane-owned Hypermesh data in the provisioned non-public schema.

Verify the baseline before applying additive migrations under the schema lock.
Existing unrelated schemas are never implicitly adopted.
"""
import os
import hashlib

from sqlalchemy import create_engine, text
from controlplane_events.owner_schema import migrate
from controlplane_events.store import normalize_sync_url

from hypermesh_service.owner_version import REVISION, bundle_text, expected_digest, version_matches, expected_versions, upgrade_required, upgrade_text, admission_upgrade_text, certification_upgrade_text, order_fill_upgrade_text, lease_upgrade_text, lab_hosts_upgrade_text, inactivity_upgrade_text, token_attempt_upgrade_text, renter_organization_upgrade_text, selling_hold_upgrade_text, accounting_upgrade_text


def _ready(connection, digest: str) -> bool:
    schema = connection.scalar(text('SELECT current_schema()'))
    if schema == 'public':
        raise ValueError('provision the owner schema before service startup')
    connection.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(current_schema(),0))'))
    exists = connection.scalar(text("SELECT to_regclass(current_schema() || '.owner_schema_version')"))
    if not exists:
        return False
    versions = connection.execute(text('SELECT revision,sha256 FROM owner_schema_version')).all()
    expected = expected_versions(digest)
    # Only an exact known prefix may advance. Each DDL and receipt commits
    # under the owner schema lock; unknown or drifted versions are refused.
    versions = list(versions)
    if upgrade_required() and 0 < len(versions) < len(expected) and sorted(versions) == expected[:len(versions)]:
        for index, ddl in ((1, upgrade_text()), (2, admission_upgrade_text()), (3, certification_upgrade_text()), (4, order_fill_upgrade_text()), (5, lease_upgrade_text()), (6, lab_hosts_upgrade_text()), (7, inactivity_upgrade_text()), (8, token_attempt_upgrade_text()), (9, renter_organization_upgrade_text()), (10, selling_hold_upgrade_text())):
            if len(versions) <= index:
                connection.exec_driver_sql(ddl)
                revision, sha256 = expected[index]
                connection.execute(text('INSERT INTO owner_schema_version VALUES (:revision,:sha256)'),
                                   {'revision': revision, 'sha256': sha256})
                versions.append((revision, sha256))
    if not version_matches(versions, digest):
        raise ValueError('Plane owner migration identity differs')
    if upgrade_required():
        _accounting_schema(connection)
        _bot_schema(connection)
        _organization_accounting_schema(connection)
        _lease_decision_schema(connection)
        _gateway_key_schema(connection)
        _meter_reading_schema(connection)
        _meter_forward_schema(connection)
        _meter_admission_schema(connection)
        _client_machine_schema(connection)
        _peer_inventory_schema(connection)
        _peer_status_schema(connection)
        _safety_retention_schema(connection)
        _software_control_schema(connection)
        _sustained_certification_schema(connection)
        _certification_protocol_schema(connection)
        _benchmark_claim_schema(connection)
        _certification_shape_schema(connection)
        _certification_policy_schema(connection)
        _certification_suggestion_schema(connection)
        _peer_lease_request_schema(connection)
        _device_reboot_hold_schema(connection)
        _fleet_management_schema(connection)
        _gateway_control_schema(connection)
        _peer_owner_schema(connection)
        _squad_forum_schema(connection)
        _squad_p384_schema(connection)
        _quota_grant_schema(connection)
        _admission_runtime_tag_schema(connection)
        _runtime_image_ref_schema(connection)
        _lease_gateway_run_schema(connection)
        _owner_host_drain_schema(connection)
        _callback_lease_schema(connection)
        _tunnel_revoke_audit_schema(connection)
        _gateway_router_documents_schema(connection)
        _auth_token_issuance_schema(connection)
        _domain_schema(connection)
    return True


def _accounting_schema(connection):
    # Keep additive feature identities outside the exact-match base ledger.
    # Builds through 0011 retain their original schema identity on rolling
    # deployment and rollback; new builds independently verify the feature.
    ddl = accounting_upgrade_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    if not connection.scalar(text("SELECT to_regclass(current_schema() || '.plane_feature_schema')")):
        connection.exec_driver_sql("CREATE TABLE plane_feature_schema (name text PRIMARY KEY, sha256 text NOT NULL)")
    found = connection.execute(text("SELECT sha256 FROM plane_feature_schema WHERE name='neutral_accounting'")).scalar_one_or_none()
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text("INSERT INTO plane_feature_schema VALUES ('neutral_accounting', :digest)"), {'digest': digest})
    elif found != digest:
        raise ValueError('Plane accounting migration identity differs')


def _bot_schema(connection):
    from hypermesh_service.owner_version import bot_upgrade_text
    ddl = bot_upgrade_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.execute(text("SELECT sha256 FROM plane_feature_schema WHERE name='visor_bots'")).scalar_one_or_none()
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text("INSERT INTO plane_feature_schema VALUES ('visor_bots', :digest)"), {'digest': digest})
    elif found != digest:
        raise ValueError('Plane bot migration identity differs')


def _organization_accounting_schema(connection):
    from hypermesh_service.owner_version import organization_accounting_upgrade_text
    ddl = organization_accounting_upgrade_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.execute(text("SELECT sha256 FROM plane_feature_schema WHERE name='organization_accounting'")).scalar_one_or_none()
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text("INSERT INTO plane_feature_schema VALUES ('organization_accounting', :digest)"), {'digest': digest})
    elif found != digest:
        raise ValueError('Plane organization accounting migration identity differs')


def _lease_decision_schema(connection):
    from hypermesh_service.owner_version import bundle_path
    ddl = bundle_path().with_name('0015.sql').read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.execute(text("SELECT sha256 FROM plane_feature_schema WHERE name='lease_owner_decisions'")).scalar_one_or_none()
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text("INSERT INTO plane_feature_schema VALUES ('lease_owner_decisions',:digest)"),{'digest':digest})
    elif found != digest:
        raise ValueError('Plane lease decision migration identity differs')


def _gateway_key_schema(connection):
    from hypermesh_service.owner_version import bundle_path
    ddl = bundle_path().with_name('0016.sql').read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.execute(text("SELECT sha256 FROM plane_feature_schema WHERE name='gateway_key_custody'")).scalar_one_or_none()
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text("INSERT INTO plane_feature_schema VALUES ('gateway_key_custody',:digest)"), {'digest':digest})
    elif found != digest:
        raise ValueError('Plane gateway key migration identity differs')


def _meter_reading_schema(connection):
    from hypermesh_service.owner_version import bundle_path
    ddl = bundle_path().with_name('0017.sql').read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.execute(text("SELECT sha256 FROM plane_feature_schema WHERE name='meter_readings'")).scalar_one_or_none()
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text("INSERT INTO plane_feature_schema VALUES ('meter_readings',:digest)"), {'digest':digest})
    elif found != digest:
        raise ValueError('Plane meter reading migration identity differs')


def _meter_forward_schema(connection):
    from hypermesh_service.owner_version import bundle_path
    ddl = bundle_path().with_name('0018.sql').read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.execute(text("SELECT sha256 FROM plane_feature_schema WHERE name='meter_forwards'")).scalar_one_or_none()
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text("INSERT INTO plane_feature_schema VALUES ('meter_forwards',:digest)"), {'digest':digest})
    elif found != digest:
        raise ValueError('Plane meter forward migration identity differs')


def _meter_admission_schema(connection):
    from hypermesh_service.owner_version import bundle_path
    ddl = bundle_path().with_name('0019.sql').read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.execute(text("SELECT sha256 FROM plane_feature_schema WHERE name='meter_admissions'")).scalar_one_or_none()
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text("INSERT INTO plane_feature_schema VALUES ('meter_admissions',:digest)"), {'digest':digest})
    elif found != digest:
        raise ValueError('Plane meter admission migration identity differs')


def _client_machine_schema(connection):
    from hypermesh_service.owner_version import bundle_path
    ddl = bundle_path().with_name('0022.sql').read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.execute(text("SELECT sha256 FROM plane_feature_schema WHERE name='client_machines'")).scalar_one_or_none()
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text("INSERT INTO plane_feature_schema VALUES ('client_machines',:digest)"), {'digest': digest})
    elif found != digest:
        raise ValueError('Plane client machine migration identity differs')


def ensure_schema(engine) -> None:
    """Provision or upgrade using the caller's owner-role engine."""
    ddl = bundle_text()
    digest = expected_digest(ddl)
    with engine.begin() as connection:
        ready = _ready(connection, digest)
    if not ready:
        try:
            migrate(engine, revision=REVISION, ddl=ddl)
        except ValueError as exc:
            if 'identity' in str(exc).lower():
                # Another replica may have installed and upgraded after our
                # empty-schema check released its transaction lock.
                with engine.begin() as connection:
                    if _ready(connection, digest):
                        return
                raise ValueError('Plane owner migration identity differs') from exc
            raise ValueError('provision the owner schema before service startup') from exc
        with engine.begin() as connection:
            if not _ready(connection, digest):
                raise ValueError('provision the owner schema before service startup')


def ensure_s3rch_test_tenant(engine):
    """Load the declared TEST fixture before serving, never from a browser request."""
    name = os.environ.get("PLANE_TEST_S3RCH_TENANT_NAME")
    if name is None:
        return
    tenant = os.environ.get("SEA_ENROLLMENT_TENANT_ID")
    if (name != "s3r.ch TEST" or tenant != "afee9b29-1706-5590-bbbf-e58df8945ac0"
            or os.environ.get("HYPERMESH_DEPLOYMENT_TIER", "test") != "test"):
        raise ValueError("Invalid s3r.ch TEST tenant fixture")
    with engine.begin() as connection:
        values = {"tenant": tenant, "name": name}
        connection.execute(text(
            "INSERT INTO tenants (id, name, is_active) VALUES (:tenant, :name, true) "
            "ON CONFLICT DO NOTHING"
        ), values)
        if not connection.scalar(text(
            "SELECT is_active FROM tenants WHERE id = :tenant AND name = :name"
        ), values):
            raise ValueError("Missing, conflicting or inactive s3r.ch TEST tenant")


def main() -> int:
    from hypermesh_service.accounting import accounting_database_url
    from hypermesh_service.database_budget import pool_options

    url = os.environ.get('DATABASE_URL', '').strip()
    if not url:
        raise ValueError('DATABASE_URL is required for owner schema startup')
    engine = create_engine(normalize_sync_url(url), **pool_options(1))
    try:
        ensure_schema(engine)
        ensure_s3rch_test_tenant(engine)
        from hypermesh_service import marketplace_fixture
        marketplace_fixture.ensure(engine)
    finally:
        engine.dispose()
    if os.environ.get("ACCOUNTING_BACKEND", "internal") == "internal":
        accounting_url = normalize_sync_url(accounting_database_url(os.environ, url))
        if accounting_url != normalize_sync_url(url):
            accounting_engine = create_engine(accounting_url, **pool_options(1))
            try:
                ensure_accounting_grant_schema(accounting_engine)
            finally:
                accounting_engine.dispose()
    return 0


def _peer_inventory_schema(connection):
    from hypermesh_service.owner_version import bundle_path
    ddl = bundle_path().with_name('0023.sql').read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.execute(text("SELECT sha256 FROM plane_feature_schema WHERE name='peer_inventory'")).scalar_one_or_none()
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text("INSERT INTO plane_feature_schema VALUES ('peer_inventory',:digest)"), {'digest': digest})
    elif found != digest:
        raise ValueError('Plane peer inventory migration identity differs')


def _peer_status_schema(connection):
    from hypermesh_service.owner_version import bundle_path
    ddl = bundle_path().with_name('0024.sql').read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.execute(text("SELECT sha256 FROM plane_feature_schema WHERE name='peer_status'")).scalar_one_or_none()
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text("INSERT INTO plane_feature_schema VALUES ('peer_status',:digest)"), {'digest': digest})
    elif found != digest:
        raise ValueError('Plane peer status migration identity differs')

def _safety_retention_schema(connection):
    from hypermesh_service.owner_version import bundle_path
    ddl = bundle_path().with_name('0025.sql').read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.execute(text("SELECT sha256 FROM plane_feature_schema WHERE name='safety_retention'")).scalar_one_or_none()
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text("INSERT INTO plane_feature_schema VALUES ('safety_retention',:digest)"), {'digest': digest})
    elif found != digest:
        raise ValueError('Plane safety retention migration identity differs')



def _software_control_schema(connection):
    from hypermesh_service.owner_version import bundle_path

    legacy_ddl = bundle_path().with_name('0026.sql').read_text()
    legacy_digest = hashlib.sha256(legacy_ddl.encode()).hexdigest()
    legacy = connection.execute(text(
        "SELECT sha256 FROM plane_feature_schema WHERE name='host_software_control'"
    )).scalar_one_or_none()
    if legacy is not None and legacy != legacy_digest:
        raise ValueError('Plane host software control migration identity differs')

    ddl = bundle_path().with_name('0028.sql').read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    applied = connection.execute(text(
        "SELECT sha256 FROM plane_feature_schema WHERE name='host_software_control_owner_schema'"
    )).scalar_one_or_none()
    existing = connection.scalar(text(
        "SELECT to_regclass(quote_ident(current_schema()) || '.hypermesh_software_commands') IS NOT NULL"
    ))
    if applied is not None:
        if applied != digest or existing is not True:
            raise ValueError('Plane host software control migration identity differs')
        return
    if existing is not (legacy is not None):
        raise ValueError('Plane host software control migration identity differs')
    connection.exec_driver_sql(ddl)
    if legacy is None:
        # Older builds look up this compatibility marker before their DDL.
        # The owner-schema marker below records the actual corrective SQL.
        connection.execute(text(
            "INSERT INTO plane_feature_schema VALUES ('host_software_control',:digest)"
        ), {'digest': legacy_digest})
    connection.execute(text(
        "INSERT INTO plane_feature_schema VALUES ('host_software_control_owner_schema',:digest)"
    ), {'digest': digest})


def _sustained_certification_schema(connection):
    from hypermesh_service.owner_version import bundle_path
    ddl = bundle_path().with_name('0027.sql').read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.execute(text("SELECT sha256 FROM plane_feature_schema WHERE name='sustained_certification'")).scalar_one_or_none()
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text("INSERT INTO plane_feature_schema VALUES ('sustained_certification',:digest)"), {'digest':digest})
    elif found != digest:
        raise ValueError('Plane sustained certification migration identity differs')

def _certification_protocol_schema(connection):
    from hypermesh_service.owner_version import bundle_path
    ddl = bundle_path().with_name('0029.sql').read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.execute(text("SELECT sha256 FROM plane_feature_schema WHERE name='required_certification_protocol'")).scalar_one_or_none()
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text("INSERT INTO plane_feature_schema VALUES ('required_certification_protocol',:digest)"), {'digest':digest})
    elif found != digest:
        raise ValueError('Plane certification protocol migration identity differs')


def _benchmark_claim_schema(connection):
    from hypermesh_service.owner_version import bundle_path
    ddl = bundle_path().with_name('0030.sql').read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.execute(text("SELECT sha256 FROM plane_feature_schema WHERE name='benchmark_claim'")).scalar_one_or_none()
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text("INSERT INTO plane_feature_schema VALUES ('benchmark_claim',:digest)"), {'digest':digest})
    elif found != digest:
        raise ValueError('Plane benchmark claim migration identity differs')


def _certification_shape_schema(connection):
    from hypermesh_service.owner_version import bundle_path
    ddl = bundle_path().with_name('0031.sql').read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    legacy_digest = '651b7468dc5d5ab4d234345a42c305e3e325fd61ef80a7fd71c94bd938ba0e0e'
    legacy = connection.execute(text(
        "SELECT sha256 FROM plane_feature_schema WHERE name='certification_shape'"
    )).scalar_one_or_none()
    applied = connection.execute(text(
        "SELECT sha256 FROM plane_feature_schema WHERE name='certification_shape_owner_schema'"
    )).scalar_one_or_none()
    if legacy not in (None, legacy_digest) or (
        applied is not None and (applied != digest or legacy != legacy_digest)
    ):
        raise ValueError('Plane certification shape migration identity differs')
    if legacy is not None:
        return

    connection.exec_driver_sql(ddl)
    # Older builds require the legacy marker to recognize the existing tables.
    # Record the SQL actually applied under a separate owner-schema marker.
    connection.execute(text(
        "INSERT INTO plane_feature_schema VALUES ('certification_shape',:digest)"
    ), {'digest': legacy_digest})
    connection.execute(text(
        "INSERT INTO plane_feature_schema VALUES ('certification_shape_owner_schema',:digest)"
    ), {'digest': digest})


def _certification_policy_schema(connection):
    from hypermesh_service.owner_version import bundle_path
    ddl = bundle_path().with_name('0032.sql').read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.execute(text(
        "SELECT sha256 FROM plane_feature_schema WHERE name='certification_job_policy'"
    )).scalar_one_or_none()
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text(
            "INSERT INTO plane_feature_schema VALUES ('certification_job_policy',:digest)"
        ), {'digest': digest})
    elif found != digest:
        raise ValueError('Plane certification job policy migration identity differs')


def _certification_suggestion_schema(connection):
    from hypermesh_service.owner_version import bundle_path
    ddl = bundle_path().with_name('0033.sql').read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.execute(text(
        "SELECT sha256 FROM plane_feature_schema WHERE name='certification_threshold_suggestion'"
    )).scalar_one_or_none()
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text(
            "INSERT INTO plane_feature_schema VALUES ('certification_threshold_suggestion',:digest)"
        ), {'digest': digest})
    elif found != digest:
        raise ValueError('Plane certification threshold suggestion migration identity differs')


def _peer_lease_request_schema(connection):
    from hypermesh_service.owner_version import bundle_path
    ddl = bundle_path().with_name('0034.sql').read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.execute(text(
        "SELECT sha256 FROM plane_feature_schema WHERE name='peer_lease_requests'"
    )).scalar_one_or_none()
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text(
            "INSERT INTO plane_feature_schema VALUES ('peer_lease_requests',:digest)"
        ), {'digest': digest})
    elif found != digest:
        raise ValueError('Plane peer lease request migration identity differs')


def _device_reboot_hold_schema(connection):
    from hypermesh_service.owner_version import bundle_path

    ddl = bundle_path().with_name('0035.sql').read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.execute(text(
        "SELECT sha256 FROM plane_feature_schema WHERE name='device_reboot_hold'"
    )).scalar_one_or_none()
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text(
            "INSERT INTO plane_feature_schema VALUES ('device_reboot_hold', :digest)"
        ), {'digest': digest})
    elif found != digest:
        raise ValueError('Plane device reboot hold migration identity differs')


def _fleet_management_schema(connection):
    from hypermesh_service.owner_version import bundle_path

    ddl = bundle_path().with_name("0036.sql").read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    applied = connection.scalar(text("SELECT sha256 FROM plane_feature_schema WHERE name='fleet_management'"))
    if applied is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text("INSERT INTO plane_feature_schema VALUES ('fleet_management', :digest)"), {"digest": digest})
    elif applied != digest:
        raise ValueError("Plane fleet management migration identity differs")


def _gateway_control_schema(connection):
    from hypermesh_service.owner_version import bundle_path

    ddl = bundle_path().with_name("0037.sql").read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    applied = connection.scalar(text("SELECT sha256 FROM plane_feature_schema WHERE name='gateway_control'"))
    if applied is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text("INSERT INTO plane_feature_schema VALUES ('gateway_control', :digest)"), {"digest": digest})
    elif applied != digest:
        raise ValueError("Plane gateway control migration identity differs")


def _squad_forum_schema(connection):
    from hypermesh_service.owner_version import bundle_path

    ddl = bundle_path().with_name('0038.sql').read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.execute(text(
        "SELECT sha256 FROM plane_feature_schema WHERE name='squad_forum_delegation'"
    )).scalar_one_or_none()
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text(
            "INSERT INTO plane_feature_schema VALUES ('squad_forum_delegation', :digest)"
        ), {'digest': digest})
    elif found != digest:
        raise ValueError('Plane squad forum delegation migration identity differs')


def ensure_accounting_grant_schema(engine):
    """Install only Plane's grant feature on an already provisioned accounting ledger."""
    with engine.begin() as connection:
        connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(current_schema(), 0))"))
        if not connection.scalar(text("SELECT to_regclass('accounting_scope_state')")):
            raise ValueError("Provision the Plane internal accounting ledger before grant schema startup")
        connection.exec_driver_sql(
            "CREATE TABLE IF NOT EXISTS plane_feature_schema (name text PRIMARY KEY, sha256 text NOT NULL)"
        )
        _quota_grant_schema(connection)


def _quota_grant_schema(connection):
    from hypermesh_service.owner_version import bundle_path

    for path, name in ((bundle_path().with_name("0039.sql"), "accounting_grant_audit"),
                           (bundle_path().with_name("0075.sql"), "accounting_token_grants")):
        ddl = path.read_text()
        digest = hashlib.sha256(ddl.encode()).hexdigest()
        applied = connection.scalar(text(
            "SELECT sha256 FROM plane_feature_schema WHERE name=:name"
        ), {"name": name})
        if applied is None:
            connection.exec_driver_sql(ddl)
            connection.execute(text(
                "INSERT INTO plane_feature_schema VALUES (:name, :digest)"
            ), {"name": name, "digest": digest})
        elif applied != digest:
            raise ValueError("Plane quota grant migration identity differs")


def _admission_runtime_tag_schema(connection):
    from hypermesh_service.owner_version import bundle_path

    ddl = bundle_path().with_name("0040.sql").read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.scalar(text(
        "SELECT sha256 FROM plane_feature_schema WHERE name='admission_runtime_tag'"
    ))
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text(
            "INSERT INTO plane_feature_schema VALUES ('admission_runtime_tag', :digest)"
        ), {"digest": digest})
    elif found != digest:
        raise ValueError("Plane admission runtime tag migration identity differs")


def _runtime_image_ref_schema(connection):
    from hypermesh_service.owner_version import bundle_path

    ddl = bundle_path().with_name("0041.sql").read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.scalar(text(
        "SELECT sha256 FROM plane_feature_schema WHERE name='runtime_image_ref'"
    ))
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text(
            "INSERT INTO plane_feature_schema VALUES ('runtime_image_ref', :digest)"
        ), {"digest": digest})
    elif found != digest:
        raise ValueError("Plane runtime image reference migration identity differs")


def _lease_gateway_run_schema(connection):
    from hypermesh_service.owner_version import bundle_path

    ddl = bundle_path().with_name("0042.sql").read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.scalar(text(
        "SELECT sha256 FROM plane_feature_schema WHERE name='lease_gateway_run_state'"
    ))
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text(
            "INSERT INTO plane_feature_schema VALUES ('lease_gateway_run_state', :digest)"
        ), {"digest": digest})
    elif found != digest:
        raise ValueError("Plane lease gateway run migration identity differs")


def _owner_host_drain_schema(connection):
    from hypermesh_service.owner_version import bundle_path

    ddl = bundle_path().with_name("0046.sql").read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.scalar(text(
        "SELECT sha256 FROM plane_feature_schema WHERE name='owner_host_drain'"
    ))
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text(
            "INSERT INTO plane_feature_schema VALUES ('owner_host_drain', :digest)"
        ), {"digest": digest})
    elif found != digest:
        raise ValueError("Plane owner host drain migration identity differs")


def _callback_lease_schema(connection):
    from hypermesh_service.owner_version import bundle_path

    ddl = bundle_path().with_name("0047.sql").read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.scalar(text(
        "SELECT sha256 FROM plane_feature_schema WHERE name='callback_lease'"
    ))
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text(
            "INSERT INTO plane_feature_schema VALUES ('callback_lease', :digest)"
        ), {"digest": digest})
    elif found != digest:
        raise ValueError("Plane callback lease migration identity differs")


def _tunnel_revoke_audit_schema(connection):
    from hypermesh_service.owner_version import bundle_path

    ddl = bundle_path().with_name("0048.sql").read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.scalar(text(
        "SELECT sha256 FROM plane_feature_schema WHERE name='tunnel_revoke_audit'"
    ))
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text(
            "INSERT INTO plane_feature_schema VALUES ('tunnel_revoke_audit', :digest)"
        ), {"digest": digest})
    elif found != digest:
        raise ValueError("Plane tunnel revoke audit migration identity differs")


def _squad_p384_schema(connection):
    from hypermesh_service.owner_version import bundle_path

    ddl = bundle_path().with_name("0049.sql").read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.scalar(text(
        "SELECT sha256 FROM plane_feature_schema WHERE name='squad_p384'"
    ))
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text(
            "INSERT INTO plane_feature_schema VALUES ('squad_p384', :digest)"
        ), {"digest": digest})
    elif found != digest:
        raise ValueError("Plane Squad P-384 migration identity differs")


def _peer_owner_schema(connection):
    from hypermesh_service.owner_version import bundle_path

    ddl = bundle_path().with_name("0050.sql").read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.scalar(text(
        "SELECT sha256 FROM plane_feature_schema WHERE name='gateway_peer_owners'"
    ))
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text(
            "INSERT INTO plane_feature_schema VALUES ('gateway_peer_owners', :digest)"
        ), {"digest": digest})
    elif found != digest:
        raise ValueError("Plane Gateway peer owner migration identity differs")


def _gateway_router_documents_schema(connection):
    from hypermesh_service.owner_version import bundle_path

    ddl = bundle_path().with_name("0051.sql").read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.scalar(text(
        "SELECT sha256 FROM plane_feature_schema WHERE name='gateway_router_documents'"
    ))
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text(
            "INSERT INTO plane_feature_schema VALUES ('gateway_router_documents', :digest)"
        ), {"digest": digest})
    elif found != digest:
        raise ValueError("Plane Gateway router documents migration identity differs")


def _auth_token_issuance_schema(connection):
    from hypermesh_service.owner_version import bundle_path

    ddl = bundle_path().with_name("0052.sql").read_text()
    digest = hashlib.sha256(ddl.encode()).hexdigest()
    found = connection.scalar(text(
        "SELECT sha256 FROM plane_feature_schema WHERE name='auth_token_issuance'"
    ))
    if found is None:
        connection.exec_driver_sql(ddl)
        connection.execute(text(
            "INSERT INTO plane_feature_schema VALUES ('auth_token_issuance', :digest)"
        ), {"digest": digest})
    elif found != digest:
        raise ValueError("Plane Auth issuance migration identity differs")


def _domain_schema(connection):
    from hypermesh_service.owner_version import bundle_path

    base = bundle_path()
    for name, path in (
        ("identity_scope", base.with_name("0053.sql")),
        ("acl_policy", base.with_name("0054.sql")),
        ("payment_ledger", base.with_name("0055.sql")),
        ("storage_settings", base.with_name("0056.sql")),
        ("consumer_event_inbox", base.with_name("0057.sql")),
        ("storage_metadata", base.with_name("0058.sql")),
        ("acl_history", base.with_name("0059.sql")),
        ("budget_operations", base.with_name("0060.sql")),
        ("status_probes", base.with_name("0061.sql")),
        ("storage_recovery", base.with_name("0062.sql")),
        ("sea_enrollment", base.with_name("0063.sql")),
        ("network_authority", base.with_name("0064.sql")),
        ("room_webhooks", base.with_name("0065.sql")),
        ("social_post_grants", base.with_name("0066.sql")),
        ("acl_vault_pointers", base.with_name("0067.sql")),
        ("stream_controller", base.with_name("0068.sql")),
        ("marketplace_listings", base.with_name("0069.sql")),
        ("api_key_scope", base.with_name("0070.sql")),
        ("acl_contact_lanes", base.with_name("0071.sql")),
        ("retired_replacements", base.with_name("0072.sql")),
        ("benchmark_revision", base.with_name("0073.sql")),
        ("ai_persistence", base.with_name("0074.sql")),
        ("payment_usage_identifier", base.with_name("0076.sql")),
        ("lab_controller", base.with_name("0077.sql")),
        ("user_wallet_commands", base.with_name("0078.sql")),
        ("payment_card_attempts", base.with_name("0079.sql")),
        ("payment_obligation_rails", base.with_name("0080.sql")),
        ("host_privacy", base.with_name("0081.sql")),
        ("conversation_messages", base.with_name("0082.sql")),
        ("ai_review_journal", base.with_name("0083.sql")),
        ("ai_decision_journal", base.with_name("0084.sql")),
        ("ai_decision_tasks", base.with_name("0085.sql")),
        ("native_machine_binding", base.with_name("0086.sql")),
        ("payment_usd_events", base.with_name("0087.sql")),
        ("native_machine_reference", base.with_name("0088.sql")),
        ("payment_card_country_counts", base.with_name("0089.sql")),
        ("verification_status", base.with_name("0090.sql")),
        ("api_key_owner_closures", base.with_name("0091.sql")),
    ):
        ddl = path.read_text()
        digest = hashlib.sha256(ddl.encode()).hexdigest()
        found = connection.scalar(text(
            "SELECT sha256 FROM plane_feature_schema WHERE name=:name"
        ), {"name": name})
        if found is None:
            connection.exec_driver_sql(ddl)
            connection.execute(text(
                "INSERT INTO plane_feature_schema VALUES (:name, :digest)"
            ), {"name": name, "digest": digest})
        elif found != digest:
            raise ValueError(f"Plane {name} migration identity differs")


if __name__ == '__main__':
    raise SystemExit(main())
