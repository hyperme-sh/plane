#!/usr/bin/env bash
# Give this job an isolated PostgreSQL socket without allocating a bridge.
set -euo pipefail
work=$(mktemp -d /tmp/plane-pg.XXXXXXXX)
container=
cleanup() {
  if [[ -n "$container" ]]; then
    docker stop "$container" >/dev/null
    docker rm -v "$container" >/dev/null
  fi
  rm -rf -- "$work"
}
trap cleanup EXIT
mkdir "$work/socket"
export POSTGRES_PASSWORD
POSTGRES_PASSWORD=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
container=$(docker run -d --network none \
  --mount "type=bind,src=$work/socket,dst=/var/run/postgresql" \
  -e POSTGRES_PASSWORD \
  postgres:17.12@sha256:2c8b5bd9fc09bfde001dd6a6f7cd19294a20be098d555b64c945a1de8a233a49 \
  -c listen_addresses='')
for ((i=0; i<60; i++)); do
  # The entrypoint briefly starts a temporary server during initdb.
  if docker exec "$container" sh -c 'test "$(cat /proc/1/comm)" = postgres && pg_isready -q -U postgres'; then
    export TEST_DATABASE_URL="postgresql+psycopg://postgres:${POSTGRES_PASSWORD}@/postgres?host=$work/socket"
    "$@"
    exit
  fi
  sleep 1
done
echo 'PostgreSQL fixture did not become ready' >&2
exit 1
