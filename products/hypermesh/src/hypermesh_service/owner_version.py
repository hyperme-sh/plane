"""Shared owner-schema identity used by startup and the enrollment guard."""
import hashlib
import os
from pathlib import Path

from controlplane_events.owner_schema import COMMON_DDL

REVISION = '0001_owner_schema'
UPGRADE_REVISION = '0002_private_pin_cleanup'
BASELINE_DDL_SHA256 = 'ebb971bf86958107779dea62b930d4bcf0fad156d3ad6db9077278e6c788ee54'


def bundle_path() -> Path:
    configured = os.environ.get('HYPERMESH_OWNER_SCHEMA_FILE', '').strip()
    if configured:
        return Path(configured)
    return Path(__file__).with_name('migrations') / '0001.sql'


def bundle_text() -> str:
    return bundle_path().read_text()


def expected_digest(ddl: str | None = None) -> str:
    body = bundle_text() if ddl is None else ddl
    return hashlib.sha256((COMMON_DDL + body).encode()).hexdigest()


def upgrade_text() -> str:
    return bundle_path().with_name('0002.sql').read_text()


def upgrade_required() -> bool:
    return hashlib.sha256(bundle_text().encode()).hexdigest() == BASELINE_DDL_SHA256


def expected_versions(digest: str):
    versions = [(REVISION, digest)]
    if upgrade_required():
        versions.append((UPGRADE_REVISION, hashlib.sha256(upgrade_text().encode()).hexdigest()))
        versions.append(('0003_admission_reports', hashlib.sha256(admission_upgrade_text().encode()).hexdigest()))
        versions.append(("0004_certification_evidence", hashlib.sha256(certification_upgrade_text().encode()).hexdigest()))
        versions.append(("0005_order_fill_clocks", hashlib.sha256(order_fill_upgrade_text().encode()).hexdigest()))
        versions.append(("0006_lease_terms", hashlib.sha256(lease_upgrade_text().encode()).hexdigest()))
        versions.append(("0007_lab_host_designations", hashlib.sha256(lab_hosts_upgrade_text().encode()).hexdigest()))
        versions.append(("0008_model_inactivity_history", hashlib.sha256(inactivity_upgrade_text().encode()).hexdigest()))
        versions.append(("0009_token_attempts", hashlib.sha256(token_attempt_upgrade_text().encode()).hexdigest()))
        versions.append(("0010_renter_organization", hashlib.sha256(renter_organization_upgrade_text().encode()).hexdigest()))
        versions.append(("0011_selling_holds", hashlib.sha256(selling_hold_upgrade_text().encode()).hexdigest()))
    return versions


def version_matches(versions, digest: str) -> bool:
    return sorted(versions) == expected_versions(digest)


def admission_upgrade_text():
    return bundle_path().with_name('0003.sql').read_text()


def certification_upgrade_text():
    return bundle_path().with_name("0004.sql").read_text()


def order_fill_upgrade_text():
    return bundle_path().with_name("0005.sql").read_text()


def lease_upgrade_text():
    return bundle_path().with_name("0006.sql").read_text()


def lab_hosts_upgrade_text():
    return bundle_path().with_name("0007.sql").read_text()


def inactivity_upgrade_text():
    return bundle_path().with_name("0008.sql").read_text()


def token_attempt_upgrade_text():
    return bundle_path().with_name("0009.sql").read_text()


def renter_organization_upgrade_text():
    return bundle_path().with_name("0010.sql").read_text()


def selling_hold_upgrade_text():
    return bundle_path().with_name("0011.sql").read_text()


def accounting_upgrade_text():
    return bundle_path().with_name("0012.sql").read_text()


def bot_upgrade_text():
    return bundle_path().with_name("0013.sql").read_text()


def organization_accounting_upgrade_text():
    return bundle_path().with_name("0014.sql").read_text()
