#!/usr/bin/env bash
set -euo pipefail
qualifier_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cd "${1:?Pass the qualified distribution directory}"
target=${2:?Pass the job-owned candidate image name}
python3 -m zipfile -c tested-dist.zip *.whl *.tar.gz
docker build -f "$qualifier_dir/Dockerfile.qualified" --label "org.opencontainers.image.revision=$GITHUB_SHA" -t "$target" .
probe=$(docker create --network none "$target")
roundtrip=$(mktemp)
trap 'docker rm -v "$probe" >/dev/null; rm -f "$roundtrip"' EXIT
docker cp "$probe:/qualified/tested-dist.zip" "$roundtrip"
cmp tested-dist.zip "$roundtrip"
