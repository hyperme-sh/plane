#!/usr/bin/env bash
# Publish a local, single-platform runtime under the immutable version.
set -euo pipefail
ref="${GHCR_IMAGE:?}:${VERSION_TAG:?}"
local_image=${LOCAL_IMAGE:?}
[[ "$VERSION_TAG" =~ ^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]
export DOCKER_CONFIG
DOCKER_CONFIG=$(mktemp -d "$RUNNER_TEMP/publish-docker.XXXXXX")
trap 'rm -rf -- "$DOCKER_CONFIG"' EXIT
printf '%s' "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
if ! digest=$(docker buildx imagetools inspect "$ref" --format '{{.Manifest.Digest}}' 2>"$DOCKER_CONFIG/lookup.err"); then
  case "$(<"$DOCKER_CONFIG/lookup.err")" in
    "ERROR: $ref: not found"|"$ref: not found"|"no such manifest: $ref"|"manifest unknown") ;;
    *) cat "$DOCKER_CONFIG/lookup.err" >&2; exit 1 ;;
  esac
  revision=$(docker image inspect "$local_image" --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}')
  [[ "$revision" == "$GITHUB_SHA" ]]
  docker tag "$local_image" "$ref"
  docker push "$ref"
  digest=$(docker buildx imagetools inspect "$ref" --format '{{.Manifest.Digest}}')
fi
[[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]
docker pull "$GHCR_IMAGE@$digest"
revision=$(docker image inspect "$GHCR_IMAGE@$digest" --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}')
[[ "$revision" == "$GITHUB_SHA" ]]
printf 'digest=%s\n' "$digest" >> "$GITHUB_OUTPUT"
