#!/usr/bin/env bash
# Reuse an immutable version tag from GHCR when this commit already published it.
set -euo pipefail

version_ref="${GHCR_IMAGE:?}:${VERSION_TAG:?}"
[[ "$GITHUB_SHA" =~ ^[0-9a-f]{40}$ ]]

# 0 = recovered version; 1 = version tag not in registry (try other paths); 2+ = fatal.
recover_from_registry() {
  : "${GH_TOKEN:?}" || return 2
  local work err_file revision image_json
  work=$(mktemp -d "$RUNNER_TEMP/recover-docker.XXXXXX") || return 2
  export DOCKER_CONFIG="$work"
  err_file="$work/lookup.err"
  printf '%s' "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin >/dev/null 2>&1 || return 2
  if ! docker buildx imagetools inspect "$version_ref" --raw >/dev/null 2>"$err_file"; then
    case "$(<"$err_file")" in
      "ERROR: $version_ref: not found"|"$version_ref: not found"|"no such manifest: $version_ref"|"manifest unknown")
        return 1
        ;;
      *)
        cat "$err_file" >&2
        return 2
        ;;
    esac
  fi
  if ! image_json=$(docker buildx imagetools inspect "$version_ref" --format '{{json .Image}}' 2>"$err_file"); then
    cat "$err_file" >&2
    return 2
  fi
  if ! revision=$(
    jq -er --arg sha "$GITHUB_SHA" \
      '(.["linux/amd64"] // .).config.Labels["org.opencontainers.image.revision"] // empty' <<<"$image_json"
  ); then
    printf 'missing image revision label on %s\n' "$version_ref" >&2
    return 2
  fi
  [[ "$revision" == "$GITHUB_SHA" ]] || {
    printf 'registry revision %s does not match %s\n' "$revision" "$GITHUB_SHA" >&2
    return 2
  }
  printf 'found=true\n' >> "${GITHUB_OUTPUT:?}" || return 2
  return 0
}

set +e
recover_from_registry
recover_status=$?
set -e
if [[ "$recover_status" -eq 0 ]]; then
  exit 0
fi
if [[ "$recover_status" -ne 1 ]]; then
  exit "$recover_status"
fi
