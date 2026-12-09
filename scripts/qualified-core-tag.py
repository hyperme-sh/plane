"""Resolve Plane Core publication from an existing version tag and GitHub Actions."""

import base64
import json
import re
import subprocess
import sys
import tomllib
from datetime import datetime
from urllib.parse import quote


REPOSITORY = "hyperme-sh/plane"
WORKFLOW = ".github/workflows/core.yml"
NUMBER = r"(?:0|[1-9][0-9]*)"
SELECTOR = re.compile(rf"(?:core/)?(v{NUMBER}\.{NUMBER}\.{NUMBER})")
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = r"sha256:[0-9a-f]{64}"
ARCHIVE_NAME = re.compile(r"core-candidate-([0-9a-f]{64})")
PUSH_STEP = "Publish and verify the exact qualified core"
PREPARE = "Prepare the exact OCI candidate for qualification"
RECORD = "Record the tested Core candidate for approval"
UPLOAD = "Retain the on-demand Core candidate"


def github(path):
    result = subprocess.run(["gh", "api", f"repos/{REPOSITORY}/{path}"], check=True,
                            stdout=subprocess.PIPE, timeout=60)
    return json.loads(result.stdout)


def positive(value):
    if type(value) is not int or value < 1:
        raise ValueError("Invalid GitHub run, attempt or artifact identifier")
    return value


def source_revision(selector, fetch):
    ref = fetch(f"git/ref/tags/{selector}")
    if ref["ref"] != f"refs/tags/{selector}":
        raise ValueError("Source tag differs from the requested version")
    obj = ref["object"]
    seen = set()
    while SHA.fullmatch(obj["sha"]) and obj["sha"] not in seen:
        if obj["type"] == "commit":
            return obj["sha"]
        if obj["type"] != "tag":
            break
        seen.add(obj["sha"])
        obj = fetch(f"git/tags/{obj['sha']}")["object"]
    raise ValueError("Source tag does not resolve to a commit")


def source_file(name, revision, fetch):
    file = fetch(f"contents/products/hypermesh/{name}?ref={revision}")
    if file["encoding"] != "base64":
        raise ValueError("Unknown source file encoding")
    return base64.b64decode(file["content"]).decode("utf-8")


def verify_version(core_only, version, revision, fetch):
    if core_only:
        dockerfile = source_file("Dockerfile.core", revision, fetch)
        versions = re.findall(r"^ARG CORE_VERSION=(.*)$", dockerfile, re.MULTILINE)
        if versions or version != "v0.2.3":
            if versions != [version[1:]]:
                raise ValueError("Core image version differs from the authorized tag")
            return
    # Core v0.2.3 predates an independently versioned image.
    project = tomllib.loads(source_file("pyproject.toml", revision, fetch))["project"]
    if project["version"] != version[1:]:
        raise ValueError("Plane package version differs from the authorized tag")


def pages(fetch, path, field):
    separator = "&" if "?" in path else "?"
    page, count = 1, 0
    while True:
        listing = fetch(f"{path}{separator}per_page=100&page={page}")
        rows = listing[field]
        yield from rows
        count += len(rows)
        if len(rows) < 100 or count == listing.get("total_count"):
            if count != listing.get("total_count", count):
                raise ValueError(f"Incomplete GitHub {field} listing")
            return
        page += 1


def eligible(run, revision, core_only):
    return (run["head_sha"] == revision and run["path"] == WORKFLOW
            and run["conclusion"] == "success"
            and (run.get("repository") or {}).get("full_name") == REPOSITORY
            and (run.get("head_repository") or {}).get("full_name") == REPOSITORY
            and ((run["event"] == "push" and run["head_branch"] == "main")
                 or (core_only and run["event"] == "workflow_dispatch")))


def producers(jobs, name, required):
    result = {}
    for job in jobs:
        if job["name"] != name or job["conclusion"] != "success":
            continue
        steps = {step["name"] for step in job["steps"] if step["conclusion"] == "success"}
        if not required <= steps:
            continue
        attempt = positive(job["run_attempt"])
        if attempt in result:
            raise ValueError("Multiple qualification producers in one run attempt")
        result[attempt] = job
    return result


def push_candidates(run_id, revision, jobs):
    producers_by_attempt = producers(jobs, "publish-core", {PUSH_STEP})
    name = re.compile(rf"Qualified core (ci-{revision}-{run_id}-([1-9][0-9]*)) ({DIGEST})")
    for job in jobs:
        if job["conclusion"] != "success" or not job["name"].startswith("Qualified core "):
            continue
        match = name.fullmatch(job["name"])
        if not match or int(match[2]) not in producers_by_attempt or int(match[2]) > positive(job["run_attempt"]):
            raise ValueError("Core push record does not match its publication attempt")
        yield match[3], match[1], "", ""


def timestamp(value):
    when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if when.tzinfo is None:
        raise ValueError("Missing time zone in GitHub job metadata")
    return when


def upload_interval(job):
    step = next(step for step in job["steps"] if step["name"] == UPLOAD)
    start = step.get("started_at") or job["started_at"]
    end = step.get("completed_at") or job["completed_at"]
    return timestamp(start), timestamp(end)


def artifact_records(run_id, revision, jobs_by_attempt, fetch):
    result = {}
    for artifact in pages(fetch, f"actions/runs/{run_id}/artifacts", "artifacts"):
        name = artifact["name"]
        if not name.startswith("core-candidate-"):
            continue
        match = ARCHIVE_NAME.fullmatch(name)
        if not match:
            raise ValueError("Invalid Core candidate artifact name")
        owner = artifact.get("workflow_run")
        if owner is not None and (owner["id"] != run_id or owner["head_sha"] != revision):
            raise ValueError("Archive belongs to a different Core qualification")
        created = timestamp(artifact["created_at"])
        attempts = [attempt for attempt, job in jobs_by_attempt.items()
                    if within_upload(job, created)]
        if len(attempts) != 1 or attempts[0] in result:
            raise ValueError("Cannot bind the Core archive to one successful producer attempt")
        artifact_id = str(positive(artifact["id"]))
        result[attempts[0]] = ("sha256:" + match[1], "" if artifact["expired"] else artifact_id)
    return result


def within_upload(job, created):
    start, end = upload_interval(job)
    return start <= created <= end


def archive_candidates(run_id, revision, version, jobs, fetch):
    jobs_by_attempt = producers(jobs, "public-core", {PREPARE, RECORD, UPLOAD})
    archived = artifact_records(run_id, revision, jobs_by_attempt, fetch)
    name = re.compile(rf"Qualified core archive {re.escape(version)} ({DIGEST})")
    for job in jobs:
        if job["conclusion"] != "success" or not job["name"].startswith("Qualified core archive "):
            continue
        match = name.fullmatch(job["name"])
        recorded_at = positive(job["run_attempt"])
        # A partial rerun of the reporting job may refer to the previous producer.
        attempt = max((a for a in jobs_by_attempt if a <= recorded_at), default=None)
        if not match or attempt is None:
            raise ValueError("Archive qualification does not match the version or a producer attempt")
        digest, artifact_id = archived.get(attempt, (match[1], ""))
        if digest != match[1]:
            raise ValueError("Conflicting archive qualification digests")
        archived[attempt] = (digest, artifact_id)
    if len(archived) > 1:
        raise ValueError("Ambiguous Core archive producer attempts")
    for digest, artifact_id in archived.values():
        yield digest, "", str(run_id), artifact_id


def resolve(selector, fetch=github):
    match = SELECTOR.fullmatch(selector)
    if not match:
        raise ValueError("Expected a stable vX.Y.Z or core/vX.Y.Z version")
    version = match[1]
    core_only = selector.startswith("core/")
    revision = source_revision(selector, fetch)
    verify_version(core_only, version, revision, fetch)
    path = f"actions/workflows/core.yml/runs?head_sha={quote(revision)}&status=success"
    candidates = set()
    for run in pages(fetch, path, "workflow_runs"):
        if not eligible(run, revision, core_only):
            continue
        run_id = positive(run["id"])
        jobs = list(pages(fetch, f"actions/runs/{run_id}/jobs?filter=all", "jobs"))
        if run["event"] == "push":
            candidates.update(push_candidates(run_id, revision, jobs))
        else:
            candidates.update(archive_candidates(run_id, revision, version, jobs, fetch))
    if len(candidates) != 1:
        raise ValueError("Missing or ambiguous Core qualification for the authorized version")
    digest, tag, run, artifact_id = candidates.pop()
    return {"revision": revision, "digest": digest, "tag": tag, "run": run, "artifact_id": artifact_id}


if __name__ == "__main__":
    try:
        selector, = sys.argv[1:]
        for key, value in resolve(selector).items():
            print(f"{key}={value}")
    except (ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        sys.exit(f"Core qualification refused: {error}")
