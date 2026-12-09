#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
unset PYTHONPATH UV_NO_SYNC
[[ "${OWNER_TEST_FIXTURES:-0}" == 1 ]]
source scripts/fixture-options.sh
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
uv build --all-packages --out-dir "$scratch/dist" >&2
uv export --frozen --all-packages --no-dev "${export_options[@]}" --no-emit-workspace --no-hashes --format requirements-txt --output-file "$scratch/requirements.txt" >&2
uv venv --python 3.13 "$scratch/installed" >&2
uv pip sync --python "$scratch/installed/bin/python" "$scratch/requirements.txt" >&2
uv pip install --no-config --python "$scratch/installed/bin/python" --no-deps "${fixture_wheels[@]}" "$scratch"/dist/*.whl >&2
cd "$scratch"
"$scratch/installed/bin/python" -I -c 'import pathlib, sys, hypermesh_service; assert pathlib.Path(hypermesh_service.__file__).resolve().is_relative_to(pathlib.Path(sys.prefix).resolve())'
"$scratch/installed/bin/python" -I -c 'from hypermesh_service.contract_client import resolve_contract_client; from hypermesh_service import schema_startup'
