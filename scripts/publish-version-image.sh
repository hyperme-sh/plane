#!/usr/bin/env bash
# Resolve the digest from the image built in this job before checking the registry tag.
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
expected="sha256:$(skopeo inspect --raw "$snapshot" | sha256sum | cut -d ' ' -f 1)"
[[ "$expected" =~ ^sha256:[0-9a-f]{64}$ ]]

export DOCKER_CONFIG="$work/docker"
mkdir "$DOCKER_CONFIG"
printf '%s' "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
if observed=$(docker buildx imagetools inspect "$ref" --format '{{.Manifest.Digest}}' 2>"$work/lookup.err"); then
  if [[ "$observed" != "$expected" ]]; then
    echo "$ref already identifies different bytes" >&2
    exit 1
  fi
else
  case "$(<"$work/lookup.err")" in
    "ERROR: $ref: not found"|"$ref: not found"|"no such manifest: $ref"|"manifest unknown") ;;
    *) cat "$work/lookup.err" >&2; exit 1 ;;
  esac
  skopeo copy --authfile "$DOCKER_CONFIG/config.json" --all --preserve-digests "$snapshot" "docker://$ref"
fi
[[ "$(docker buildx imagetools inspect "$ref" --format '{{.Manifest.Digest}}')" == "$expected" ]]
printf 'digest=%s\n' "$expected" >> "$GITHUB_OUTPUT"
