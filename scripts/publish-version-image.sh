#!/usr/bin/env bash
# Publish the local build only when the version is absent.
set -euo pipefail
ref="${GHCR_IMAGE:?}:${VERSION_TAG:?}"
local_image=${LOCAL_IMAGE:?}
[[ "$VERSION_TAG" =~ ^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]
work=$(mktemp -d "$RUNNER_TEMP/publish-image.XXXXXX")
trap 'rm -rf -- "$work"' EXIT

revision=$(docker image inspect "$local_image" --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}')
[[ "$revision" == "$GITHUB_SHA" ]]
snapshot="oci:$work/image:runtime"
skopeo copy --format oci "docker-daemon:$local_image" "$snapshot"
if [[ "${SAVE_RUNTIME:-}" == true ]]; then
  skopeo copy "$snapshot" "oci-archive:$RUNNER_TEMP/checked-runtime.tar"
fi
export DOCKER_CONFIG="$work/docker"
mkdir "$DOCKER_CONFIG"
printf '%s' "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
if docker buildx imagetools inspect "$ref" --raw >/dev/null 2>"$work/lookup.err"; then
  docker buildx imagetools inspect "$ref" --format '{{json .Image}}' |
    jq -e --arg sha "$GITHUB_SHA" '(.["linux/amd64"] // .).config.Labels["org.opencontainers.image.revision"] == $sha' >/dev/null
else
  case "$(<"$work/lookup.err")" in
    "ERROR: $ref: not found"|"$ref: not found"|"no such manifest: $ref"|"manifest unknown") ;;
    *) cat "$work/lookup.err" >&2; exit 1 ;;
  esac
  skopeo copy --authfile "$DOCKER_CONFIG/config.json" --all "$snapshot" "docker://$ref"
fi

if [[ "${CORE_ALIASES:-}" == true ]]; then
  current=$(gh api "repos/$GITHUB_REPOSITORY/commits/main" --jq .sha)
  [[ "$current" == "$GITHUB_SHA" ]] || exit 0
  for tag in latest "${VERSION_TAG%.*}"; do
    skopeo copy --authfile "$DOCKER_CONFIG/config.json" --all "$snapshot" "docker://$GHCR_IMAGE:$tag"
  done
fi
