#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
python=$(uv python find 3.13)
scratch=$(mktemp -d)
ci_labels=()
if [[ -n "${INFRA_CI_RUN:-}" ]]; then
  ci_labels=(--label com.fyberlabs.ci=terraform-ci --label "com.fyberlabs.ci.repository=${GITHUB_REPOSITORY:?}" --label "com.fyberlabs.ci.run=$INFRA_CI_RUN")
fi
owned_image=1
image="plane-preparation:$(git rev-parse HEAD)-$(basename "$scratch" | tr '[:upper:]' '[:lower:]')"
if [[ "$#" == 2 && "$1" == --image ]]; then image="$2"; owned_image=0
elif [[ "$#" != 0 ]]; then echo 'Usage: check-distribution.sh [--image IMAGE]' >&2; exit 2; fi
cleanup() { if [[ "$owned_image" == 1 ]]; then docker image rm "$image" >/dev/null 2>&1 || true; fi; rm -rf "$scratch"; }
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
mkdir "$scratch/source" "$scratch/tool" "$scratch/layers"
git archive HEAD | tar -xf - -C "$scratch/source"
"$python" scripts/distribution_audit.py source "$scratch/source"
version=8.30.1
archive="gitleaks_${version}_linux_x64.tar.gz"
curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' "https://github.com/gitleaks/gitleaks/releases/download/v${version}/${archive}" -o "$scratch/$archive"
printf '%s  %s\n' 551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb "$scratch/$archive" | sha256sum --check
tar -xzf "$scratch/$archive" -C "$scratch/tool" gitleaks
scan() {
  local status=0
  "$scratch/tool/gitleaks" dir "$1" --config "$PWD/.gitleaks.toml" --redact --no-banner \
    --max-archive-depth 3 --ignore-gitleaks-allow --report-format json --report-path "$scratch/findings.json" || status=$?
  if [[ "$status" == 1 && "$1" == "$scratch/layers" && -s "$scratch/findings.json" ]]; then
    "$python" scripts/classify_source_findings.py "$scratch/findings.json" "$scratch/layers" \
      licenses/sources.json .github/workflows/source-scan-baseline.json
    return "$?"
  fi
  if [[ "$status" != 0 && -f "$scratch/findings.json" ]]; then
    "$python" - "$scratch/findings.json" <<'PYSCAN'
import json,sys
for row in json.load(open(sys.argv[1])):
    print(json.dumps({key:row.get(key) for key in ('File','StartLine','RuleID')}))
PYSCAN
  fi
  return "$status"
}
scan "$scratch/source"
# Build only the archived revision. Neither checkout credentials nor local files enter the context.
if [[ "$owned_image" == 1 ]]; then
  : "${INFRA_CI_RUN:?Central nightly build identity required}"
  docker build "${ci_labels[@]}" --build-arg "SOURCE_SHA=$(git rev-parse HEAD)" \
    --tag "$image" -f products/hypermesh/Dockerfile.core "$scratch/source"
fi
[[ "$(docker image inspect "$image" --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}')" == "$(git rev-parse HEAD)" ]]
docker save --output "$scratch/image.tar" "$image"
python3 scripts/assert-no-source-bundles.py "$scratch/image.tar"
"$python" scripts/distribution_audit.py image "$scratch/image.tar" --output "$scratch/layers"
scan "$scratch/layers"
# Static metadata only: no server, database, credentials or external requests.
docker run "${ci_labels[@]}" --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
  --mount "type=bind,src=$PWD/scripts/check_open_boundary.py,dst=/check_open_boundary.py,readonly" \
  --mount "type=bind,src=$PWD/scripts/distribution_audit.py,dst=/audit.py,readonly" \
  --mount "type=bind,src=$PWD/scripts/owner_legal.py,dst=/owner_legal.py,readonly" \
  --mount "type=bind,src=$scratch/source/products/hypermesh/src,dst=/audit-source,readonly" \
  --entrypoint /app/.venv/bin/python "$image" /audit.py installed /audit-source
docker run "${ci_labels[@]}" --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges \
  --mount "type=bind,src=$PWD/scripts/owner_legal.py,dst=/owner_legal.py,readonly" \
  --mount "type=bind,src=$scratch/source,dst=/owner-source,readonly" \
  --entrypoint /app/.venv/bin/python "$image" /owner_legal.py installed /owner-source --bundle /usr/share/doc/hypermesh-plane
bash scripts/check-library-replacement.sh "$image"
printf 'Source and container checks passed for %s. Publication remains separately authorized.\n' "$(git rev-parse HEAD)"
