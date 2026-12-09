#!/usr/bin/env bash
# Qualify the candidate contract through its actual HTTP owner and Auth consumer.
set -euo pipefail
cd "$(dirname "$0")/../../../.."
unset PYTHONPATH UV_NO_SYNC SKIP_TESTCONTAINERS
docker info >/dev/null
source scripts/fixture-options.sh
uv sync --frozen --all-packages "${sync_options[@]}"
if (( ${#fixture_wheels[@]} )); then
  uv pip install --no-config --python .venv/bin/python --no-deps "${fixture_wheels[@]}"
  .venv/bin/python scripts/verify_preparation_environment.py "$PWD"
fi
# Builds both current owner distributions, then executes the retained native
# owner/Auth/PostgreSQL cases outside this checkout against each artifact mode.
bash scripts/check-artifacts.sh
