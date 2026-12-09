"""Verify release selection and replay using offline GitHub and OCI fixtures."""
import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
from urllib.parse import parse_qs, unquote, urlsplit
import zipfile

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("qualified_core", ROOT / "scripts/qualified-core-tag.py")
core = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(core)

REPO = "hyperme-sh/plane"
VERSION = "v0.2.8"
SHA = "8" * 40
MANIFEST = b'{"schemaVersion":2}'
DIGEST = "sha256:" + hashlib.sha256(MANIFEST).hexdigest()
OTHER_DIGEST = "sha256:" + "3" * 64
RUN = 420
ATTEMPT = 2
PUSH_TAG = f"ci-{SHA}-{RUN}-{ATTEMPT}"
START = "2026-12-01T12:00:00Z"
END = "2026-12-01T12:30:00Z"


def job(name, job_id):
    return {
        "id": job_id, "name": name, "head_sha": SHA, "run_id": RUN, "run_attempt": ATTEMPT,
        "status": "completed", "conclusion": "success", "started_at": START,
        "completed_at": END, "steps": [],
    }


def run_record(event):
    return {
        "id": RUN, "run_attempt": ATTEMPT, "event": event, "path": ".github/workflows/core.yml",
        "head_sha": SHA, "head_branch": "main" if event == "push" else "core-release",
        "status": "completed", "conclusion": "success", "repository": {"full_name": REPO},
        "head_repository": {"full_name": REPO},
    }


def executable(directory, name, script):
    path = directory / name
    path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + script)
    path.chmod(0o755)


@pytest.mark.parametrize(
    ("registry_digest", "snapshot", "image_revision", "image_version", "archive_override", "success"),
    [
        (DIGEST, MANIFEST, SHA, VERSION[1:], {}, True),
        (OTHER_DIGEST, MANIFEST, SHA, VERSION[1:], {}, False),
        (DIGEST, MANIFEST + b"wrong", SHA, VERSION[1:], {}, False),
        (DIGEST, MANIFEST, "0" * 40, VERSION[1:], {}, False),
        (DIGEST, MANIFEST, SHA, "0.2.9", {}, False),
        ("", MANIFEST, SHA, VERSION[1:], {}, True),
        ("", MANIFEST, SHA, VERSION[1:], {"version": "v0.2.9"}, False),
        ("", MANIFEST, SHA, VERSION[1:], {"revision": "0" * 40}, False),
        ("", MANIFEST, SHA, VERSION[1:], {"digest": OTHER_DIGEST}, False),
        ("", MANIFEST + b"wrong", SHA, VERSION[1:], {}, False),
    ],
    ids=["published", "retagged", "different-bytes", "wrong-revision", "wrong-core-version",
         "first-publication", "archive-version", "archive-revision", "archive-digest", "archive-bytes"],
)
def test_writer_checks_qualified_archive_or_existing_version(tmp_path, registry_digest, snapshot,
                                                             image_revision, image_version, archive_override, success):
    workflow = yaml.safe_load((ROOT / ".github/workflows/publish-stable-runtime.yml").read_text())
    writer, = [step for step in workflow["jobs"]["publish"]["steps"] if "CORE_DIGEST" in step.get("env", {})]
    # The only permitted archive read is the resolver-selected ID during a first publication.
    executable(tmp_path, "gh", '''
if [[ "$*" == "api repos/$GITHUB_REPOSITORY/commits/refs/tags/$SOURCE_TAG --jq .sha" ]]; then
    echo "$CORE_REVISION"
elif [[ -z "$REGISTRY_DIGEST" && "$*" == "api repos/$GITHUB_REPOSITORY/actions/artifacts/17/zip" ]]; then
    cat "$ARCHIVE"
else
    echo "unexpected gh $*" >> "$CALLS"
    exit 1
fi
''')
    executable(tmp_path, "docker", '''
case "$1 $2" in
    "login ghcr.io") cat >/dev/null ;;
    "manifest inspect")
        if [[ -z "$REGISTRY_DIGEST" && ! -f "$RUNNER_TEMP/pushed-${3##*:}" ]]; then
            echo 'manifest unknown' >&2; exit 1
        fi ;;
    "buildx imagetools")
        if [[ -n "$REGISTRY_DIGEST" ]]; then echo "$REGISTRY_DIGEST"; else cat "$RUNNER_TEMP/pushed-${4##*:}"; fi ;;
    *) echo "unexpected docker $*" >> "$CALLS"; exit 1 ;;
esac
''')
    executable(tmp_path, "skopeo", '''
if [[ "$1" == "copy" && "${@: -1}" == dir:* &&
      ( "${@: -2:1}" == "docker://ghcr.io/hyperme-sh/plane/core:v0.2.8" ||
        ( -z "$REGISTRY_DIGEST" && "${@: -2:1}" == oci-archive:*/core.oci.tar:core ) ) ]]; then
    dir="${@: -1}"
    cp "$MANIFEST" "${dir#dir:}/manifest.json"
elif [[ "$1" == "copy" && -z "$REGISTRY_DIGEST" && "${@: -2:1}" == dir:* &&
        ( "${@: -1}" == "docker://ghcr.io/hyperme-sh/plane/core:v0.2.8" ||
          "${@: -1}" == "docker://ghcr.io/hyperme-sh/plane/core:v0.2" ) ]]; then
    target="${@: -1}"
    echo "$CORE_DIGEST" > "$RUNNER_TEMP/pushed-${target##*:}"
elif [[ "$*" == *"inspect --config dir:"* ]]; then
    cat "$IMAGE_CONFIG"
else
    echo "unexpected skopeo $*" >> "$CALLS"
    exit 1
fi
''')
    manifest = tmp_path / "manifest"
    manifest.write_bytes(snapshot)
    config = tmp_path / "image.json"
    config.write_text(json.dumps({"config": {"Labels": {
        "org.opencontainers.image.revision": image_revision,
        "org.opencontainers.image.version": image_version,
    }}}))
    archive_path = tmp_path / "test.zip"
    if not registry_digest:
        with zipfile.ZipFile(archive_path, "w") as archive:
            metadata = {"version": VERSION, "revision": SHA, "digest": DIGEST, **archive_override}
            archive.writestr("candidate.json", json.dumps(metadata))
            archive.writestr("core.oci.tar", b"fixture")
    calls = tmp_path / "unexpected"
    env = {
        "PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path),
        "GITHUB_ACTOR": "fixture", "GITHUB_REPOSITORY": REPO, "GH_TOKEN": "fixture",
        "RUNNER_TEMP": str(tmp_path), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "SOURCE_TAG": "core/" + VERSION, "CORE_TAG": "", "CORE_DIGEST": DIGEST, "CORE_REVISION": SHA,
        "CORE_CANDIDATE_RUN": str(RUN), "CORE_ARTIFACT_ID": "" if registry_digest else "17",
        "REGISTRY_DIGEST": registry_digest, "MANIFEST": str(manifest), "IMAGE_CONFIG": str(config),
        "CALLS": str(calls), "ARCHIVE": str(archive_path),
    }
    result = subprocess.run(["bash", "-c", writer["run"]], env=env, capture_output=True, text=True, timeout=10)
    assert (result.returncode == 0) == success, result.stderr
    published = {path.name for path in tmp_path.glob("pushed-*")}
    assert published == ({"pushed-v0.2", "pushed-v0.2.8"} if success and not registry_digest else set())
    if calls.exists():
        pytest.fail(calls.read_text())


class CoreHistory:
    """Single-repository REST responses. Reject unexpected paths, selectors and pagination."""

    def __init__(self, event):
        self.run = run_record(event)
        self.tag = {"type": "commit", "sha": SHA}
        self.package_version = self.core_version = VERSION[1:]
        self.artifacts = []
        if event == "push":
            self.producer = job("publish-core", 71)
            self.producer["steps"] = self.steps("Publish and verify the exact qualified core")
            self.record = job(f"Qualified core {PUSH_TAG} {DIGEST}", 72)
        else:
            self.producer = job("public-core", 71)
            self.producer["steps"] = self.steps(
                "Prepare the exact OCI candidate for qualification",
                "Record the tested Core candidate for approval", "Retain the on-demand Core candidate",
            )
            self.record = job(f"Qualified core archive {VERSION} {DIGEST}", 72)
        self.jobs = [self.producer, self.record]

    @staticmethod
    def steps(*names):
        return [{"name": name, "conclusion": "success", "status": "completed", "number": index}
                for index, name in enumerate(names, start=1)]

    def archive(self, digest=DIGEST):
        return {
            "name": "core-candidate-" + digest.removeprefix("sha256:"), "id": 17, "expired": False,
            "created_at": "2026-12-01T12:15:00Z",
            "workflow_run": {"id": RUN, "head_sha": SHA, "head_branch": self.run["head_branch"]},
        }

    def fetch(self, url):
        parsed = urlsplit(url)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)
        if path.startswith("git/ref/tags/"):
            return {"ref": "refs/tags/" + path.removeprefix("git/ref/tags/"), "object": self.tag}
        if path == "git/tags/" + "a" * 40:
            return {"object": {"type": "commit", "sha": SHA}}
        if path.startswith("contents/products/hypermesh/"):
            assert query == {"ref": [SHA]}
            files = {
                "Dockerfile.core": f"ARG CORE_VERSION={self.core_version}\n",
                "pyproject.toml": f'[project]\nversion = "{self.package_version}"\n',
            }
            return {"encoding": "base64", "content": base64.b64encode(files[Path(path).name].encode()).decode()}
        assert query.get("page") == ["1"] and query.get("per_page") == ["100"]
        if path == "actions/workflows/core.yml/runs":
            assert query.get("head_sha") == [SHA]
            return {"total_count": 1, "workflow_runs": [self.run]}
        if path == f"actions/runs/{RUN}/jobs":
            assert query.get("filter") == ["all"]
            return {"total_count": len(self.jobs), "jobs": self.jobs}
        if path == f"actions/runs/{RUN}/artifacts":
            return {"total_count": len(self.artifacts), "artifacts": self.artifacts}
        pytest.fail(f"Unexpected GitHub API route {url}")


@pytest.mark.parametrize("selector", [str(RUN), SHA, DIGEST, "main", "core/latest", "v01.2.3",
                                      VERSION + "/" + str(RUN)])
def test_only_version_tags_can_start_a_lookup(selector):
    with pytest.raises(ValueError):
        core.resolve(selector, lambda url: pytest.fail(f"Unexpected selector lookup: {url}"))


@pytest.mark.parametrize("selector", [VERSION, "core/" + VERSION])
def test_push_record_identifies_its_exact_qualified_tag(selector):
    history = CoreHistory("push")
    if selector.startswith("core/"):
        history.tag = {"type": "tag", "sha": "a" * 40}
    selected = core.resolve(selector, history.fetch)
    assert selected == {"revision": SHA, "digest": DIGEST, "tag": PUSH_TAG, "run": "", "artifact_id": ""}


@pytest.mark.parametrize("field,value", [
    ("event", "pull_request"), ("head_branch", "topic"), ("head_sha", "9" * 40),
    ("path", ".github/workflows/service.yml"), ("head_repository", {"full_name": "fixture/fork"}),
    ("repository", {"full_name": "fixture/replica"}), ("conclusion", "failure"),
])
def test_run_must_belong_to_the_tagged_owner_producer(field, value):
    history = CoreHistory("push")
    history.run[field] = value
    with pytest.raises(ValueError):
        core.resolve(VERSION, history.fetch)


@pytest.mark.parametrize("broken", ["wrong-attempt", "wrong-run", "producer-failed", "step-skipped"])
def test_push_qualification_requires_matching_producer(broken):
    history = CoreHistory("push")
    if broken == "wrong-attempt":
        history.producer["run_attempt"] = ATTEMPT - 1
    elif broken == "wrong-run":
        history.record["name"] = f"Qualified core ci-{SHA}-999-{ATTEMPT} {DIGEST}"
    elif broken == "producer-failed":
        history.producer["conclusion"] = "failure"
    else:
        history.producer["steps"][0]["conclusion"] = "skipped"
    with pytest.raises(ValueError):
        core.resolve(VERSION, history.fetch)


def test_distinct_successful_push_candidates_are_ambiguous():
    history = CoreHistory("push")
    other = job(f"Qualified core ci-{SHA}-{RUN}-1 {OTHER_DIGEST}", 83)
    other["run_attempt"] = 1
    prior_producer = dict(history.producer, id=82, run_attempt=1)
    history.jobs.extend([prior_producer, other])
    with pytest.raises(ValueError):
        core.resolve(VERSION, history.fetch)


def test_on_demand_candidate_cannot_select_a_hosted_release():
    history = CoreHistory("workflow_dispatch")
    with pytest.raises(ValueError):
        core.resolve(VERSION, history.fetch)


@pytest.mark.parametrize("selector", [VERSION, "core/" + VERSION])
def test_tagged_source_must_declare_the_selected_version(selector):
    history = CoreHistory("push")
    history.core_version = history.package_version = "1.2.3"
    with pytest.raises(ValueError):
        core.resolve(selector, history.fetch)


@pytest.mark.parametrize("expired", [False, True])
def test_dispatch_archive_identity_is_bound_to_the_exact_producer(expired):
    history = CoreHistory("workflow_dispatch")
    history.jobs = [history.producer]  # Qualification before durable digest-named jobs existed.
    archive = history.archive()
    archive["expired"] = expired
    history.artifacts = [archive]
    selected = core.resolve("core/" + VERSION, history.fetch)
    assert selected == {"revision": SHA, "digest": DIGEST, "tag": "", "run": str(RUN),
                        "artifact_id": "" if expired else "17"}


@pytest.mark.parametrize("broken", ["foreign-run", "different-revision", "outside-producer",
                                    "upload-skipped", "conflicting-bytes"])
def test_unbound_or_conflicting_dispatch_archives_are_refused(broken):
    history = CoreHistory("workflow_dispatch")
    history.jobs = [history.producer]
    archive = history.archive()
    history.artifacts = [archive]
    if broken == "foreign-run":
        archive["workflow_run"]["id"] += 1
    elif broken == "different-revision":
        archive["workflow_run"]["head_sha"] = "4" * 40
    elif broken == "outside-producer":
        archive["created_at"] = "2026-12-01T14:00:00Z"
    elif broken == "upload-skipped":
        history.producer["steps"][-1]["conclusion"] = "skipped"
    else:
        history.artifacts.append(dict(history.archive(OTHER_DIGEST), id=22))
    with pytest.raises(ValueError):
        core.resolve("core/" + VERSION, history.fetch)


def test_successful_dispatch_digest_survives_expired_artifact_storage():
    history = CoreHistory("workflow_dispatch")
    selected = core.resolve("core/" + VERSION, history.fetch)
    assert selected == {"revision": SHA, "digest": DIGEST, "tag": "", "run": str(RUN), "artifact_id": ""}


def test_dispatch_record_for_another_version_cannot_authorize_replay():
    history = CoreHistory("workflow_dispatch")
    history.record["name"] = f"Qualified core archive v0.2.9 {DIGEST}"
    with pytest.raises(ValueError):
        core.resolve("core/" + VERSION, history.fetch)


def test_named_dispatch_digest_must_match_its_retained_archive():
    history = CoreHistory("workflow_dispatch")
    history.artifacts = [history.archive(OTHER_DIGEST)]
    with pytest.raises(ValueError):
        core.resolve("core/" + VERSION, history.fetch)
