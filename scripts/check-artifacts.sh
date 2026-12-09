#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
unset PYTHONPATH UV_NO_SYNC SKIP_TESTCONTAINERS
source scripts/fixture-options.sh
source scripts/test-scope.sh
scratch=$(mktemp -d)
finish() {
  if [[ -n "${TEST_EVIDENCE_DIR:-}" ]]; then
    mkdir -p "$TEST_EVIDENCE_DIR"
    if [[ -f "$scratch/wheel.xml" ]]; then cp "$scratch/wheel.xml" "$TEST_EVIDENCE_DIR/plane-owner-wheel.xml"; fi
    if [[ -f "$scratch/sdist.xml" ]]; then cp "$scratch/sdist.xml" "$TEST_EVIDENCE_DIR/plane-owner-sdist.xml"; fi
  fi
  rm -rf "$scratch"
}
trap finish EXIT
python=.venv/bin/python
unset HYPERMESH_DEV
export HYPERMESH_TICKET_ED25519_PRIVATE_KEY_FILE="$scratch/ticket-key"
python3 -c 'import base64,os,pathlib; pathlib.Path(os.environ["HYPERMESH_TICKET_ED25519_PRIVATE_KEY_FILE"]).write_bytes(base64.b64encode(os.urandom(32)))'
uv build --all-packages --out-dir "$scratch/dist"
uv export --frozen --all-packages "${export_options[@]}" --no-emit-workspace --no-hashes --format requirements-txt --output-file "$scratch/requirements.txt"
uv venv --python 3.13 "$scratch/installed"
uv pip sync --python "$scratch/installed/bin/python" "$scratch/requirements.txt"
if (( ${#fixture_wheels[@]} )); then
  uv pip install --no-config --python "$scratch/installed/bin/python" --no-deps "${fixture_wheels[@]}" "$scratch"/dist/*.whl
else
  uv pip install --python "$scratch/installed/bin/python" --constraint "$scratch/requirements.txt" "$scratch"/dist/*.whl
fi
if (( ${#fixture_wheels[@]} )); then
  "$scratch/installed/bin/python" scripts/verify_preparation_environment.py "$PWD"
fi
mkdir -p "$scratch/run/tests" "$scratch/run/owner-schema"
cp products/hypermesh/Dockerfile products/hypermesh/Dockerfile.core "$scratch/run/"
cp products/hypermesh/src/hypermesh_service/migrations/*.sql "$scratch/run/owner-schema/"
export HYPERMESH_TEST_OWNER_SCHEMA="$scratch/run/owner-schema/0001.sql"
export HYPERMESH_OWNER_SCHEMA_FILE="$HYPERMESH_TEST_OWNER_SCHEMA"
cp -R products/hypermesh/tests/. "$scratch/run/tests/"
cp products/hypermesh/pyproject.toml "$scratch/run/pyproject.toml"
# Tests of repository deployment configuration run against the source tree;
# behavioral integration tests run outside it against installed artifacts.
(cd "$scratch/run" && "$scratch/installed/bin/python" -m pytest "${test_selection[@]}" tests/test_usd_lease_checkout.py tests/test_payment_outcome_api.py tests/test_lease_owner_reconciliation.py tests/test_neutral_accounting.py tests/test_organization_self_use.py tests/test_self_use_members_postgres.py tests/test_device_ownership.py tests/test_lab_pull_disk.py tests/test_envelope_band.py tests/test_gateway_takeover.py tests/test_tunnel_sync_peer_public_key.py tests/test_fleet_health.py tests/test_event_wire_sources.py tests/test_machine_identity_postgres.py tests/test_registered_recertification.py tests/test_qualification_model_seed.py tests/test_compact_cert.py tests/test_legacy_auth_cutover.py tests/test_owner_ban_consumers.py tests/test_model_owner_closure_policy.py tests/test_model_owner_closure_postgres.py tests/test_host_registration.py tests/test_sql_hydration_scopes.py tests/test_schema_startup_postgres.py tests/test_schema_startup.py tests/test_meter_readings.py tests/test_meter_gateway.py tests/test_meter_forwarding.py tests/test_meter_forwarding_routes.py tests/test_ticket_key_custody.py tests/test_identity_authority.py tests/test_feedback_identity.py tests/test_lease_outcome_delivery.py tests/test_experimental_classes.py tests/test_host_registration_postgres.py tests/test_host_binding_http.py tests/test_host_organization_authority.py tests/test_organization_authority.py tests/test_key_registry_scope.py tests/test_offer_request.py tests/test_host_binding_store.py tests/test_lab_report_authority.py tests/test_admission_sandbox_hop.py tests/test_violation_operations.py tests/test_program_client.py tests/test_lab_qualification.py tests/test_recertification.py tests/test_software_control.py tests/test_sustained_certification.py tests/test_lab_hosts.py tests/test_automatic_lab_bootstrap.py tests/test_certification_admin.py tests/test_onboarding_certification.py -q --junitxml="$scratch/wheel.xml")
"$python" - "$scratch" <<'REBUILD'
from pathlib import Path
import subprocess, sys, tarfile
root = Path(sys.argv[1])
for archive in (root / "dist").glob("*.tar.gz"):
    target = root / "sdist" / archive.name
    with tarfile.open(archive) as tar:
        tar.extractall(target, filter="data")
    [project] = target.iterdir()
    subprocess.run(["uv", "build", "--wheel", str(project), "--out-dir", str(root / "rebuilt")], check=True)
REBUILD
if (( ${#fixture_wheels[@]} )); then
  uv pip install --no-config --python "$scratch/installed/bin/python" --no-deps --reinstall "$scratch"/rebuilt/*.whl
else
  uv pip install --python "$scratch/installed/bin/python" --constraint "$scratch/requirements.txt" --reinstall-package hypermesh-service --reinstall-package host-binding-store "$scratch"/rebuilt/*.whl
fi
(cd "$scratch/run" && "$scratch/installed/bin/python" -m pytest "${test_selection[@]}" tests/test_usd_lease_checkout.py tests/test_payment_outcome_api.py tests/test_lease_owner_reconciliation.py tests/test_neutral_accounting.py tests/test_organization_self_use.py tests/test_self_use_members_postgres.py tests/test_device_ownership.py tests/test_lab_pull_disk.py tests/test_envelope_band.py tests/test_gateway_takeover.py tests/test_tunnel_sync_peer_public_key.py tests/test_fleet_health.py tests/test_event_wire_sources.py tests/test_machine_identity_postgres.py tests/test_registered_recertification.py tests/test_qualification_model_seed.py tests/test_compact_cert.py tests/test_legacy_auth_cutover.py tests/test_owner_ban_consumers.py tests/test_model_owner_closure_policy.py tests/test_model_owner_closure_postgres.py tests/test_host_registration.py tests/test_sql_hydration_scopes.py tests/test_schema_startup_postgres.py tests/test_schema_startup.py tests/test_meter_readings.py tests/test_meter_gateway.py tests/test_meter_forwarding.py tests/test_meter_forwarding_routes.py tests/test_ticket_key_custody.py tests/test_identity_authority.py tests/test_feedback_identity.py tests/test_lease_outcome_delivery.py tests/test_experimental_classes.py tests/test_host_registration_postgres.py tests/test_host_binding_http.py tests/test_host_organization_authority.py tests/test_organization_authority.py tests/test_key_registry_scope.py tests/test_offer_request.py tests/test_host_binding_store.py tests/test_lab_report_authority.py tests/test_admission_sandbox_hop.py tests/test_violation_operations.py tests/test_program_client.py tests/test_lab_qualification.py tests/test_recertification.py tests/test_software_control.py tests/test_sustained_certification.py tests/test_lab_hosts.py tests/test_automatic_lab_bootstrap.py tests/test_certification_admin.py tests/test_onboarding_certification.py -q --junitxml="$scratch/sdist.xml")
"$python" - "$scratch" <<'PYTEST'
from pathlib import Path
import sys
from xml.etree import ElementTree as ET
for name in ("wheel.xml", "sdist.xml"):
    root = ET.parse(Path(sys.argv[1]) / name).getroot()
    assert list(root.iter("testcase")), name
    assert not list(root.iter("skipped")), f"Skipped acceptance cases: {name}"
PYTEST

# Preparation retains the tested workspace wheels and source distributions.
if [[ -n "${PREPARED_OWNER_DIR:-}" ]]; then
  mkdir -p "$PREPARED_OWNER_DIR/dist" "$PREPARED_OWNER_DIR/consumers"
  cp "$scratch/dist"/* "$PREPARED_OWNER_DIR/dist/"
  cp "$scratch/wheel.xml" "$scratch/sdist.xml" "$PREPARED_OWNER_DIR/consumers/"
  archive=$(python3 scripts/owner_artifact.py build "$PREPARED_OWNER_DIR/dist")
  python3 scripts/owner_artifact.py export "$archive" "$PREPARED_OWNER_DIR/contract"
fi
