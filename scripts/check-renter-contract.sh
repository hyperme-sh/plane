#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
unset HYPERMESH_DEV
export HYPERMESH_TICKET_ED25519_PRIVATE_KEY_FILE="$scratch/ticket-key"
python3 -c 'import base64, os, pathlib; pathlib.Path(os.environ["HYPERMESH_TICKET_ED25519_PRIVATE_KEY_FILE"]).write_bytes(base64.b64encode(os.urandom(32)))'

report=()
if [[ -n "${TEST_EVIDENCE_DIR:-}" ]]; then
    mkdir -p "$TEST_EVIDENCE_DIR"
    report=(--junitxml="$TEST_EVIDENCE_DIR/plane-renter-contract.xml")
fi
.venv/bin/python -m pytest -q -m 'not integration' "${report[@]}" \
    products/hypermesh/tests/test_synthetic_gateway_ticket.py::test_synthetic_no_ticket_before_active_or_after_ended \
    products/hypermesh/tests/test_synthetic_gateway_ticket.py::test_no_eligible_host_is_409
