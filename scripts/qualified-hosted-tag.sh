#!/usr/bin/env bash
# Find the main job that qualified the hosted runtime for this Git tag.
set -euo pipefail
tag=${1:?stable version required}
[[ "$tag" =~ ^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]
revision=$(gh api "repos/$GITHUB_REPOSITORY/commits/refs/tags/$tag" --jq .sha)
[[ "$revision" =~ ^[a-f0-9]{40}$ ]]
gh api -H 'Accept: application/vnd.github.raw+json' \
  "repos/$GITHUB_REPOSITORY/contents/products/hypermesh/pyproject.toml?ref=$revision" |
  python3 -c 'import sys, tomllib
if tomllib.load(sys.stdin.buffer)["project"]["version"] != sys.argv[1]:
    sys.exit("Stable version differs from the tagged Plane package")' "${tag#v}"
published=$(gh api --paginate "orgs/${GITHUB_REPOSITORY%/*}/packages/container/plane%2Fruntime/versions?per_page=100" |
  jq -rs --arg tag "$tag" '[.[][] | select(.metadata.container.tags | index($tag)) | .name]
    | if length <= 1 then .[0] // "" else error("Ambiguous stable tag") end')
runs=$(gh api --method GET "repos/$GITHUB_REPOSITORY/actions/workflows/service.yml/runs" \
  -f event=push -f branch=main -f head_sha="$revision" --paginate --slurp |
  jq -r --arg sha "$revision" --arg repo "$GITHUB_REPOSITORY" '
    [.[].workflow_runs[] | select(.head_sha == $sha and .head_branch == "main" and .event == "push" and
      .head_repository.full_name == $repo and .repository.full_name == $repo and .path == ".github/workflows/service.yml")]
    | sort_by(.id) | reverse | .[].id')
for run in $runs; do
  records=$(gh api --paginate "repos/$GITHUB_REPOSITORY/actions/runs/$run/jobs?filter=all&per_page=100" |
    jq -rs --arg published "$published" '
      [.[].jobs[] | select(.conclusion == "success") |
       (.name | capture("^Qualified runtime (?<digest>sha256:[0-9a-f]{64})$").digest) as $digest |
       select($published == "" or $digest == $published) | [.run_attempt,$digest]]
      | sort | reverse | .[] | @tsv')
  while IFS=$'\t' read -r attempt digest; do
    [[ -n "$digest" ]] || continue
    status=$(gh api "repos/$GITHUB_REPOSITORY/actions/runs/$run/attempts/$attempt" --jq .conclusion)
    [[ "$status" == success ]] || continue
    printf '%s %s %s %s\n' "$revision" "$run" "$attempt" "$digest"
    exit 0
  done <<<"$records"
done
echo "No successful hosted qualification matches $tag" >&2
exit 1
