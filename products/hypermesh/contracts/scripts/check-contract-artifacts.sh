#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
unset PYTHONPATH UV_NO_SYNC
: "${TEST_DATABASE_URL:?Disposable PostgreSQL is required}"
uv lock --check
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
uv export --frozen --no-emit-project --format requirements-txt --output-file "$scratch/requirements.txt" >/dev/null
uv venv --python 3.13 "$scratch/venv"
python="$scratch/venv/bin/python"
uv pip sync --require-hashes --no-build --python "$python" "$scratch/requirements.txt"
PYTHONPATH="$PWD/src" "$python" -m pytest
uv build --out-dir "$scratch/dist"
"$python" scripts/verify_wheel.py "$scratch/dist"
uv pip install --no-build --no-deps --python "$python" "$scratch"/dist/*.whl
cp -R tests "$scratch/"
(cd "$scratch" && "$python" -I -m pytest -c /dev/null tests)
# Rebuild from the sdist; a checkout must not supply omitted package files.
"$python" - "$scratch" <<'PY'
import pathlib, sys, tarfile
root = pathlib.Path(sys.argv[1])
with tarfile.open(next((root / 'dist').glob('*.tar.gz'))) as archive:
    archive.extractall(root / 'sdist', filter='data')
PY
uv build --wheel "$scratch"/sdist/* --out-dir "$scratch/rebuilt"
"$python" scripts/verify_wheel.py "$scratch/rebuilt"
uv pip install --no-build --no-deps --reinstall --python "$python" "$scratch"/rebuilt/*.whl
(cd "$scratch" && "$python" -I -m pytest -c /dev/null tests)

# Retain the exact validated bytes for the release channel; never rebuild them.
if [[ -n "${RELEASE_ARTIFACT_DIR:-}" ]]; then
  mkdir -p "$RELEASE_ARTIFACT_DIR"
  cp "$scratch/dist"/* "$RELEASE_ARTIFACT_DIR/"
fi
