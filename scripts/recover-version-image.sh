#!/usr/bin/env bash
# Recover an immutable image only from a successful publisher receipt in this run.
set -euo pipefail

attempt=${GITHUB_RUN_ATTEMPT:?}
(( attempt > 1 )) || exit 0
until (( --attempt == 0 )); do
  digest=$(
    gh api --paginate "repos/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID/attempts/$attempt/jobs?per_page=100" |
      jq -r --arg name "$PUBLICATION_JOB_NAME" --arg revision "$GITHUB_SHA" \
        --argjson run "$GITHUB_RUN_ID" --argjson attempt "$attempt" '
        .jobs[] |
        select(.run_id == $run and .run_attempt == $attempt and .head_sha == $revision and .conclusion == "success") |
        .name | split(" / ")[-1] | select(startswith($name + " ")) | ltrimstr($name + " ")
      '
  )
  if [[ -n "$digest" ]]; then
    [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]
    export DOCKER_CONFIG
    DOCKER_CONFIG=$(mktemp -d "$RUNNER_TEMP/recover-docker.XXXXXX")
    trap 'rm -rf -- "$DOCKER_CONFIG"' EXIT
    printf '%s' "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin
    version_ref="${GHCR_IMAGE:?}:${VERSION_TAG:?}"
    [[ "$(docker buildx imagetools inspect "$version_ref" --format '{{.Manifest.Digest}}')" == "$digest" ]]
    printf 'digest=%s\n' "$digest" >> "$GITHUB_OUTPUT"
    exit 0
  fi
done
