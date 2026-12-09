#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
python3 scripts/refresh_dependency_fixtures.py
unset PYTHONPATH UV_NO_SYNC SKIP_TESTCONTAINERS
case "${1:-}" in
  '') uv lock --check ;;
  --fixtures|--renter-contracts) export OWNER_TEST_FIXTURES=1 ;;
  *) echo 'Usage: bash scripts/check-package.sh [--fixtures|--renter-contracts]' >&2; exit 2 ;;
esac
private_fixture_owned=0
cleanup_private_fixture() {
  if [[ "$private_fixture_owned" == 1 ]]; then rm -rf -- "$OWNER_PRIVATE_FIXTURE_DIR"; fi
}
trap cleanup_private_fixture EXIT
# The contract has an independent lock; verify it in both PR and main lanes.
uv lock --check --directory products/hypermesh/contracts
source scripts/fixture-options.sh
source scripts/test-scope.sh
uv sync --frozen --all-packages "${sync_options[@]}"
if (( ${#fixture_wheels[@]} )); then
  uv pip install --no-config --python .venv/bin/python --no-deps "${fixture_wheels[@]}"
  .venv/bin/python scripts/verify_preparation_environment.py "$PWD"
  if [[ "${1:-}" == --renter-contracts ]]; then
    bash scripts/check-renter-contract.sh
    exit
  fi
  .venv/bin/python -m pytest tests_tools -q
fi
scratch=$(mktemp -d)
finish() {
  if [[ -n "${TEST_EVIDENCE_DIR:-}" ]]; then
    mkdir -p "$TEST_EVIDENCE_DIR"
    if [[ -f "$scratch/source.xml" ]]; then cp "$scratch/source.xml" "$TEST_EVIDENCE_DIR/plane-owner-source.xml"; fi
  fi
  rm -rf "$scratch"
  cleanup_private_fixture
}
trap finish EXIT
python=.venv/bin/python
unset HYPERMESH_DEV
export HYPERMESH_TICKET_ED25519_PRIVATE_KEY_FILE="$scratch/ticket-key"
python3 -c 'import base64,os,pathlib; pathlib.Path(os.environ["HYPERMESH_TICKET_ED25519_PRIVATE_KEY_FILE"]).write_bytes(base64.b64encode(os.urandom(32)))'
"$python" -m pytest products/hypermesh/tests "${test_selection[@]}" -q --junitxml="$scratch/source.xml"
"$python" - "$scratch/source.xml" <<'SOURCE'
import sys
from xml.etree import ElementTree as ET
root = ET.parse(sys.argv[1]).getroot()
assert list(root.iter('testcase'))
assert not list(root.iter('skipped')), 'Source suite skipped acceptance cases'
SOURCE
bash scripts/check-artifacts.sh

if [[ -n "${PREPARED_OWNER_DIR:-}" ]]; then
  cp "$scratch/source.xml" "$PREPARED_OWNER_DIR/consumers/"
fi
