# Source from the repository root; validate bytes and graph before using fixtures.
sync_options=()
export_options=()
fixture_wheels=()
if [[ "${OWNER_TEST_FIXTURES:-0}" == 1 ]]; then
  fixture_paths=$(python3 scripts/verify_dependency_fixtures.py "$PWD" "${1:-}")
  mapfile -t fixture_wheels <<< "$fixture_paths"
  distributions=$(python3 - "${1:-}" <<'PY'
import json
import sys
from pathlib import Path
for row in json.loads(Path('tests_artifacts/dependencies/manifest.json').read_text())['dependencies']:
    print(row['distribution'])
PY
)
  while IFS= read -r distribution; do
    sync_options+=(--no-install-package "$distribution")
    export_options+=(--no-emit-package "$distribution")
  done <<< "$distributions"
fi
