#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
bash scripts/check-contract-artifacts.sh
# A frozen fixture must still match the current owner's binding DDL exactly.
python3 - <<'OWNER'
from pathlib import Path
baseline = Path('../src/hypermesh_service/migrations/0001.sql').read_text()
expected = baseline[baseline.index('CREATE TABLE host_organization_bindings'):baseline.index('CREATE TABLE hypermesh_auditor_tickets')].strip() + '\n'
assert Path('tests/owner-binding.sql').read_text() == expected
OWNER

# Contract changes must qualify the HTTP owner and auth consumer as well.
bash scripts/check-owner-consumers.sh

