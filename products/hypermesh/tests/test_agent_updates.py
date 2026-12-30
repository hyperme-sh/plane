from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID
"""Device-secret relay of a channel manifest. Storage is a fake.

The plane returns the manifest's version, commit, sha256, and size, plus
a read-only URL that expires at the configured TTL. It does not download
the artifact blobs and it does not check those hashes.
"""


import base64
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest


from hypermesh_service.updates.azure_blob import user_delegation_read_sas
from hypermesh_service.updates.source import (
    DEFAULT_SAS_TTL_S,
    DeviceUpdateLimiter,
    ManifestRejected,
    UpdateRateLimited,
    UpdateSourceCoolingDown,
    UpdateSource,
    UpdateSourceUnavailable,
    install_sas_log_redaction,
    load_update_settings,
    parse_manifest,
    redact_sas_urls,
    resolve_artifact_store,
)
from conftest import agent_headers, enroll_seed_secret
from conftest import as_operator

COMMIT = "8b1f3cf52894bf66f6f9f3c040cafcd9fbff5085"
FIXED = datetime(2026, 9, 26, 18, 0, tzinfo=UTC)
UPDATES = "/api/v1/hypermesh/agent/updates"
SEED = FYBER_AGX_DEVICE_ID
TEST_BUILD = 12
TEST_RELEASE_ID = f"{TEST_BUILD}-{COMMIT[:12]}"
PROD_BUILD = 4


def device_query(device_id: uuid.UUID = SEED) -> dict[str, str]:
    return {"device_id": str(device_id)}


def release_manifest(channel: str) -> bytes:
    version = "0.0.0" if channel == "test" else "1.2.3"
    release_id = TEST_RELEASE_ID if channel == "test" else version
    build = TEST_BUILD if channel == "test" else PROD_BUILD
    names = [
        "release.json",
        "checksums.txt",
        "checksums.txt.sig",
        "checksums.txt.asc",
        "hypermesh-release.pub",
        f"hypermesh-agent_{version}_linux_arm64",
        f"hypermesh-agent_{version}_linux_amd64",
    ]
    artifacts = [
        {"name": name, "sha256": f"{index:064x}", "size": 100 + index}
        for index, name in enumerate(names)
    ]
    return json.dumps(
        {
            "channel": channel,
            "version": version,
            "commit": COMMIT,
            "release_id": release_id,
            "build": build,
            "artifacts": artifacts,
        }
    ).encode()


class FakeArtifactStore:
    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}
        self.down = False
        self.fail_after_signs: int | None = None
        self.reads: list[str] = []
        self.signed: list[tuple[str, datetime]] = []

    async def read_blob(self, name: str) -> bytes | None:
        self.reads.append(name)
        if self.down:
            raise UpdateSourceUnavailable("storage_unreachable")
        return self.blobs.get(name)

    async def read_only_url(self, name: str, *, expires_at: datetime) -> str:
        if self.down:
            raise UpdateSourceUnavailable("storage_unreachable")
        if self.fail_after_signs is not None and len(self.signed) >= self.fail_after_signs:
            raise UpdateSourceUnavailable("storage_unreachable")
        self.signed.append((name, expires_at))
        se = expires_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return (
            f"https://hmupdates.blob.core.windows.net/agent-releases/{name}"
            f"?sp=r&se={se}&sig=testsignature"
        )


def wire(app, store: FakeArtifactStore, *, ttl: int = 600, limit: int = 30, clock=None, quota_clock=None):
    app.state.agent_updates = type(app.state.agent_updates)(
        source=UpdateSource(
            store,
            sas_ttl=timedelta(seconds=ttl),
            clock=clock or (lambda: FIXED),
        ),
        limiter=DeviceUpdateLimiter(limit=limit, window_s=3600, clock=quota_clock),
        retry_after_s=60,
    )
    return app.state.agent_updates


def loaded_store() -> FakeArtifactStore:
    store = FakeArtifactStore()
    store.blobs["channels/test.json"] = release_manifest("test")
    store.blobs["channels/prod.json"] = release_manifest("prod")
    return store


@pytest.fixture
async def agent(http_client, tenant_headers):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    return agent_headers(tenant_headers, secret)


def test_sas_query_is_redacted_and_other_queries_stay(caplog: pytest.LogCaptureFixture) -> None:
    install_sas_log_redaction()
    url = (
        "https://hmupdates.blob.core.windows.net/agent-releases/test/0.0.0/checksums.txt"
        "?sp=r&se=2026-09-26T18:10:00Z&sig=supersecret&skoid=identity"
    )
    assert redact_sas_urls("https://example.com/a?page=1") == "https://example.com/a?page=1"
    plain = redact_sas_urls(f"served {url}")
    assert "supersecret" not in plain
    assert "sig=" not in plain
    assert "skoid=" not in plain
    assert "/test/0.0.0/checksums.txt" in plain
    with caplog.at_level(logging.INFO, logger="hypermesh_service.updates"):
        logging.getLogger("hypermesh_service.updates").info("update %s", url)
    assert "supersecret" not in caplog.text
    assert "sig=" not in caplog.text
    assert "skoid=" not in caplog.text
    assert "checksums.txt" in caplog.text


def test_default_sas_ttl_is_ten_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "HYPERMESH_UPDATE_STORAGE_ACCOUNT",
        "HYPERMESH_UPDATE_CONTAINER",
        "HYPERMESH_UPDATE_SAS_TTL_S",
        "HYPERMESH_UPDATE_MANAGED_IDENTITY_CLIENT_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = load_update_settings()
    assert settings.sas_ttl_s == DEFAULT_SAS_TTL_S
    assert DEFAULT_SAS_TTL_S == 600
    assert settings.account == ""
    assert settings.container == ""


def test_azure_adapter_uses_managed_identity_only() -> None:
    text = Path(
        Path(__file__).resolve().parents[1]
        / "src/hypermesh_service/updates/azure_blob.py"
    ).read_text()
    assert "ManagedIdentityCredential" in text
    assert "DefaultAzureCredential" not in text
    assert "from_connection_string" not in text
    lowered = text.lower()
    assert "account_key" not in lowered
    assert "connection_string" not in lowered
    assert "accountkey" not in lowered


def test_user_delegation_sas_is_read_only_and_expires() -> None:
    from azure.storage.blob import UserDelegationKey

    key = UserDelegationKey()
    key.signed_oid = "00000000-0000-0000-0000-000000000001"
    key.signed_tid = "00000000-0000-0000-0000-000000000002"
    key.signed_start = "2026-09-26T17:00:00Z"
    key.signed_expiry = "2026-09-26T20:00:00Z"
    key.signed_service = "b"
    key.signed_version = "2022-11-02"
    key.value = base64.b64encode(b"k" * 64).decode()
    expires = FIXED + timedelta(seconds=600)
    url = user_delegation_read_sas(
        account_name="hmupdates",
        container_name="agentreleases",
        blob_name="test/0.0.0/checksums.txt",
        user_delegation_key=key,
        starts_at=FIXED - timedelta(minutes=5),
        expires_at=expires,
    )
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    assert parsed.scheme == "https"
    assert parsed.path == "/agentreleases/test/0.0.0/checksums.txt"
    assert query["sp"] == ["r"]
    assert query["skoid"] == ["00000000-0000-0000-0000-000000000001"]
    assert "sig" in query
    se = datetime.strptime(query["se"][0], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    assert se == expires
    logged = redact_sas_urls(url)
    assert "sig=" not in logged
    assert parsed.path in logged


def _index(**overrides: object) -> bytes:
    body: dict[str, object] = {
        "channel": "test",
        "version": "0.0.0",
        "commit": COMMIT,
        "release_id": TEST_RELEASE_ID,
        "build": TEST_BUILD,
        "artifacts": [
            {"name": "release.json", "sha256": f"{0:064x}", "size": 1},
        ],
    }
    body.update(overrides)
    return json.dumps(body).encode()


def test_manifest_hash_is_relayed_without_reading_artifacts() -> None:
    parsed = parse_manifest(release_manifest("test"), "test")
    assert parsed.version == "0.0.0"
    assert parsed.commit == COMMIT
    assert parsed.release_id == TEST_RELEASE_ID
    assert parsed.build == TEST_BUILD
    assert parsed.artifacts[0].sha256 == f"{0:064x}"
    assert parsed.artifacts[0].blob == f"test/{TEST_RELEASE_ID}/release.json"
    fallback = json.loads(release_manifest("test"))
    del fallback["release_id"]
    with pytest.raises(ManifestRejected) as missing_id:
        parse_manifest(json.dumps(fallback).encode(), "test")
    assert missing_id.value.args[0] == "release_id"
    stamped = json.loads(release_manifest("test"))
    stamped["release_id"] = "build-9"
    with pytest.raises(ManifestRejected) as bad_test_id:
        parse_manifest(json.dumps(stamped).encode(), "test")
    assert bad_test_id.value.args[0] == "release_id"
    upper = json.loads(_index())
    row = upper["artifacts"][0]
    assert isinstance(row, dict)
    row["sha256"] = "A" * 64
    with pytest.raises(ManifestRejected) as upper_sha:
        parse_manifest(json.dumps(upper).encode(), "test")
    assert upper_sha.value.args[0] == "sha256"
    with pytest.raises(ManifestRejected):
        parse_manifest(
            json.dumps(
                {
                    "channel": "prod",
                    "version": "1.2.3",
                    "commit": COMMIT,
                    "build": 1,
                    "artifacts": [{"name": "release.json", "sha256": f"{0:064x}", "size": 1}],
                }
            ).encode(),
            "test",
        )


@pytest.mark.parametrize(
    "body",
    [
        {"build": "12"},
        {"build": True},
        {"build": 1.5},
        {"build": -1},
        {"release_id": "test/../prod"},
        {"release_id": ""},
        {
            "artifacts": [
                {"name": "../prod/checksums.txt", "sha256": f"{0:064x}", "size": 1}
            ]
        },
        {"artifacts": [{"name": "a/b.txt", "sha256": f"{0:064x}", "size": 1}]},
        {"artifacts": [{"name": "foo..bar", "sha256": f"{0:064x}", "size": 1}]},
        {"artifacts": [{"name": "checksums.txt", "sha256": "abcd", "size": 1}]},
        {"artifacts": [{"name": "checksums.txt", "sha256": f"{0:064x}", "size": 0}]},
        {"artifacts": [{"name": "checksums.txt", "sha256": f"{0:064x}", "size": -1}]},
        {"artifacts": [{"name": "checksums.txt", "sha256": f"{0:064x}", "size": True}]},
        {"artifacts": [{"name": "checksums.txt", "sha256": f" {0:064x}", "size": 1}]},
    ],
)
def test_malformed_index_is_rejected_whole(body: dict[str, object]) -> None:
    raw = json.loads(_index())
    raw.update(body)
    with pytest.raises(ManifestRejected):
        parse_manifest(json.dumps(raw).encode(), "test")


@pytest.mark.asyncio
async def test_missing_release_id_is_503(http_client, app, agent) -> None:
    store = loaded_store()
    body = json.loads(store.blobs["channels/test.json"])
    del body["release_id"]
    store.blobs["channels/test.json"] = json.dumps(body).encode()
    wire(app, store)
    missing = await http_client.get(
        f"{UPDATES}/test", headers=agent, params=device_query()
    )
    assert missing.status_code == 503, missing.text
    assert missing.json()["detail"] == "update source unavailable"
    assert missing.headers["retry-after"] == "60"
    assert store.signed == []
    assert "0.0.0" not in missing.text


@pytest.mark.parametrize(
    "release_id",
    [
        "build-9",
        "0-bbbbbbbbbbbb",
        "42-BBBBBBBBBBBB",
        "42-bbbbbbbbbbb",
        "42-bbbbbbbbbbbbb",
        "1.2.3",
        "v1.2.3",
        "20260926182316",
    ],
)
def test_test_release_id_must_be_build_and_sha(release_id: str) -> None:
    raw = json.loads(_index())
    raw["release_id"] = release_id
    with pytest.raises(ManifestRejected) as raised:
        parse_manifest(json.dumps(raw).encode(), "test")
    assert raised.value.args[0] == "release_id"


@pytest.mark.parametrize(
    "release_id",
    ["v1.2.3", "1.2.4", "42-bbbbbbbbbbbb", "1.2", "01.2.3"],
)
def test_prod_release_id_must_be_version(release_id: str) -> None:
    raw = json.loads(release_manifest("prod"))
    raw["release_id"] = release_id
    with pytest.raises(ManifestRejected) as raised:
        parse_manifest(json.dumps(raw).encode(), "prod")
    assert raised.value.args[0] == "release_id"


def test_prod_release_id_matches_version_unchanged() -> None:
    parsed = parse_manifest(release_manifest("prod"), "prod")
    assert parsed.version == "1.2.3"
    assert parsed.release_id == "1.2.3"
    assert parsed.artifacts[0].blob == "prod/1.2.3/release.json"


@pytest.mark.parametrize(
    "commit",
    [
        " " + COMMIT + " ",
        COMMIT.upper(),
        COMMIT[:-1],
        COMMIT + "a",
        "8b1f3cf",
    ],
)
def test_commit_must_be_40_lowercase_hex(commit: str) -> None:
    raw = json.loads(_index())
    raw["commit"] = commit
    with pytest.raises(ManifestRejected) as raised:
        parse_manifest(json.dumps(raw).encode(), "test")
    assert raised.value.args[0] == "commit"


@pytest.mark.parametrize("key", ["url", "path", "blob", "note"])
def test_unknown_top_level_key_is_rejected(key: str) -> None:
    raw = json.loads(_index())
    raw[key] = "nope"
    with pytest.raises(ManifestRejected) as raised:
        parse_manifest(json.dumps(raw).encode(), "test")
    assert raised.value.args[0] == "unknown"


@pytest.mark.parametrize("key", ["url", "path", "blob"])
def test_unknown_artifact_key_is_rejected(key: str) -> None:
    raw = json.loads(_index())
    raw["artifacts"][0][key] = "https://example.invalid/blob?sig=secret"
    with pytest.raises(ManifestRejected) as raised:
        parse_manifest(json.dumps(raw).encode(), "test")
    assert raised.value.args[0] == "unknown"


@pytest.mark.asyncio
async def test_unknown_index_keys_are_503(
    http_client, app, agent, caplog: pytest.LogCaptureFixture
) -> None:
    store = loaded_store()
    body = json.loads(store.blobs["channels/test.json"])
    body["url"] = "https://hmupdates.blob.core.windows.net/agent-releases/test/x?sig=secret"
    body["artifacts"][0]["path"] = "test/elsewhere/checksums.txt"
    body["artifacts"][0]["blob"] = "test/elsewhere/checksums.txt"
    store.blobs["channels/test.json"] = json.dumps(body).encode()
    wire(app, store)
    with caplog.at_level(logging.WARNING, logger="hypermesh_service.updates"):
        rejected = await http_client.get(
            f"{UPDATES}/test", headers=agent, params=device_query()
        )
    assert rejected.status_code == 503, rejected.text
    assert rejected.json() == {"detail": "update source unavailable"}
    assert store.signed == []
    assert "sig=" not in rejected.text
    assert "manifest rejected reason=unknown" in caplog.text
    assert "sig=" not in caplog.text
    assert "elsewhere" not in caplog.text


def test_commit_and_sha256_are_copied_as_written() -> None:
    parsed = parse_manifest(_index(), "test")
    assert parsed.commit == COMMIT
    assert parsed.artifacts[0].sha256 == f"{0:064x}"


@pytest.mark.parametrize("build", ["42", 42.0, True, False, 0, -1, 2**63])
def test_build_must_be_a_json_integer(build: object) -> None:
    raw = json.loads(_index())
    raw["build"] = build
    with pytest.raises(ManifestRejected) as raised:
        parse_manifest(json.dumps(raw).encode(), "test")
    assert raised.value.args[0] == "build"


@pytest.mark.parametrize("channel", ["test", "prod"])
def test_build_zero_is_rejected_on_each_channel(channel: str) -> None:
    raw = json.loads(release_manifest(channel))
    raw["build"] = 0
    with pytest.raises(ManifestRejected) as raised:
        parse_manifest(json.dumps(raw).encode(), channel)
    assert raised.value.args[0] == "build"


def test_test_release_id_must_match_build_and_commit() -> None:
    raw = json.loads(_index())
    raw["build"] = 7
    with pytest.raises(ManifestRejected) as prefix:
        parse_manifest(json.dumps(raw).encode(), "test")
    assert prefix.value.args[0] == "release_id"
    raw = json.loads(_index())
    raw["release_id"] = f"{TEST_BUILD}-cccccccccccc"
    with pytest.raises(ManifestRejected) as digest:
        parse_manifest(json.dumps(raw).encode(), "test")
    assert digest.value.args[0] == "release_id"


def test_build_and_release_id_pass_through_unchanged() -> None:
    raw = json.loads(_index())
    raw["commit"] = "bbbbbbbbbbbb" + "c" * 28
    raw["release_id"] = "42-bbbbbbbbbbbb"
    raw["build"] = 42
    parsed = parse_manifest(json.dumps(raw).encode(), "test")
    assert parsed.release_id == "42-bbbbbbbbbbbb"
    assert parsed.build == 42
    assert parsed.commit == "bbbbbbbbbbbb" + "c" * 28
    assert parsed.artifacts[0].blob == "test/42-bbbbbbbbbbbb/release.json"


@pytest.mark.asyncio
async def test_http_response_copies_publish_index_build_and_release_id(
    http_client, app, agent
) -> None:
    store = FakeArtifactStore()
    body = json.loads(release_manifest("test"))
    body["commit"] = "bbbbbbbbbbbb" + "c" * 28
    body["release_id"] = "42-bbbbbbbbbbbb"
    body["build"] = 42
    store.blobs["channels/test.json"] = json.dumps(body).encode()
    wire(app, store)
    ok = await http_client.get(f"{UPDATES}/test", headers=agent, params=device_query())
    assert ok.status_code == 200, ok.text
    payload = ok.json()
    assert payload["release_id"] == "42-bbbbbbbbbbbb"
    assert payload["build"] == 42
    assert isinstance(payload["build"], int)
    assert payload["version"] == "0.0.0"
    assert payload["commit"] == "bbbbbbbbbbbb" + "c" * 28
    for row in payload["artifacts"]:
        assert row["url"].split("?", 1)[0].endswith(f"/test/42-bbbbbbbbbbbb/{row['name']}")


def test_missing_build_is_rejected() -> None:
    raw = json.loads(_index())
    del raw["build"]
    with pytest.raises(ManifestRejected) as raised:
        parse_manifest(json.dumps(raw).encode(), "test")
    assert raised.value.args[0] == "build"


def test_limiter_is_per_device() -> None:
    limiter = DeviceUpdateLimiter(limit=1, window_s=60)
    first = uuid.uuid4()
    second = uuid.uuid4()
    limiter.allow(first, now=10.0)
    with pytest.raises(UpdateRateLimited) as raised:
        limiter.allow(first, now=11.0)
    assert raised.value.retry_after >= 1
    limiter.allow(second, now=11.0)


def test_failed_source_releases_only_its_reservation():
    now = 10
    limiter = DeviceUpdateLimiter(limit=2, window_s=3600, clock=lambda: now)
    device = uuid.uuid4()
    first = limiter.allow(device)
    now += 1
    limiter.allow(device)
    limiter.source_failed(device, first, retry_after=60)
    with pytest.raises(UpdateSourceCoolingDown) as cooling:
        limiter.allow(device)
    assert cooling.value.retry_after == 60
    limiter.allow(uuid.uuid4())
    now += 60
    limiter.allow(device)
    with pytest.raises(UpdateRateLimited):
        limiter.allow(device)


@pytest.mark.asyncio
async def test_unconfigured_storage_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HYPERMESH_UPDATE_STORAGE_ACCOUNT", raising=False)
    monkeypatch.delenv("HYPERMESH_UPDATE_CONTAINER", raising=False)
    store = resolve_artifact_store()
    with pytest.raises(UpdateSourceUnavailable):
        await store.read_blob("channels/test.json")


@pytest.mark.asyncio
async def test_updates_require_device_secret(
    http_client, app, tenant_headers, agent, tenant_b, caplog: pytest.LogCaptureFixture
) -> None:
    store = loaded_store()
    wire(app, store)
    path = f"{UPDATES}/test"
    query = device_query()
    bare = await http_client.get(path, headers=agent)
    assert bare.status_code == 422, bare.text
    missing = await http_client.get(
        path,
        headers={"X-Tenant-ID": tenant_headers["X-Tenant-ID"]},
        params=query,
    )
    assert missing.status_code == 401, missing.text
    wrong = await http_client.get(
        path,
        headers=agent_headers(tenant_headers, "hm_dev_not-a-real-secret"),
        params=query,
    )
    assert wrong.status_code == 401, wrong.text
    portal = await http_client.get(path, headers=tenant_headers, params=query)
    assert portal.status_code == 401, portal.text
    other = await http_client.get(
        path,
        headers={
            "X-Tenant-ID": str(tenant_b),
            "Authorization": agent["Authorization"],
        },
        params=query,
    )
    assert other.status_code == 401, other.text
    mismatch = await http_client.get(
        path, headers=agent, params={"device_id": str(uuid.uuid4())}
    )
    assert mismatch.status_code == 403, mismatch.text

    with caplog.at_level(logging.INFO, logger="hypermesh_service.updates"):
        ok = await http_client.get(path, headers=agent, params=query)
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert set(body) == {"channel", "version", "commit", "release_id", "build", "artifacts"}
    assert body["channel"] == "test"
    assert body["version"] == "0.0.0"
    assert body["commit"] == COMMIT
    assert body["release_id"] == TEST_RELEASE_ID
    assert body["build"] == TEST_BUILD
    assert store.reads == ["channels/test.json"]
    names = [row["name"] for row in body["artifacts"]]
    assert "checksums.txt" in names
    assert "checksums.txt.sig" in names
    assert "checksums.txt.asc" in names
    assert "hypermesh-agent_0.0.0_linux_arm64" in names
    for row in body["artifacts"]:
        sas = parse_qs(urlparse(row["url"]).query)
        assert sas["sp"] == ["r"]
        assert sas["se"] == ["2026-09-26T18:10:00Z"]
        assert "sig" in sas
        assert row["sha256"]
        assert isinstance(row["size"], int)
        assert row["url"].split("?", 1)[0].endswith(f"/test/{TEST_RELEASE_ID}/{row['name']}")
    assert "https://" not in caplog.text
    assert TEST_RELEASE_ID in caplog.text
    assert f"build={TEST_BUILD}" in caplog.text
    assert all(signed[1] == FIXED + timedelta(seconds=600) for signed in store.signed)
    assert "sig=" not in caplog.text
    assert "testsignature" not in caplog.text
    spec = await http_client.get("/openapi.json")
    assert "/api/v1/hypermesh/agent/updates/{channel}" in spec.json()["paths"]


@pytest.mark.asyncio
async def test_update_channel_must_be_test_or_prod(http_client, app, agent) -> None:
    wire(app, loaded_store())
    query = device_query()
    bad = await http_client.get(f"{UPDATES}/canary", headers=agent, params=query)
    assert bad.status_code == 422, bad.text
    upper = await http_client.get(f"{UPDATES}/TEST", headers=agent, params=query)
    assert upper.status_code == 422, upper.text
    prod = await http_client.get(f"{UPDATES}/prod", headers=agent, params=query)
    assert prod.status_code == 200, prod.text
    body = prod.json()
    assert body["channel"] == "prod"
    assert body["version"] == "1.2.3"
    assert body["release_id"] == "1.2.3"
    assert body["build"] == PROD_BUILD
    assert body["artifacts"][0]["url"].split("?", 1)[0].endswith(
        f"/prod/1.2.3/{body['artifacts'][0]['name']}"
    )


@pytest.mark.asyncio
async def test_missing_release_is_204_and_unreachable_storage_is_503(
    http_client, app, agent, caplog: pytest.LogCaptureFixture
) -> None:
    store = FakeArtifactStore()
    store.blobs["test/current.json"] = json.dumps(
        {"channel": "test", "version": "0.0.0", "commit": COMMIT}
    ).encode()
    now = 100
    wire(app, store, quota_clock=lambda: now)
    query = device_query()
    missing = await http_client.get(f"{UPDATES}/test", headers=agent, params=query)
    assert missing.status_code == 204, missing.text
    assert missing.content == b""
    assert "sig=" not in missing.text
    assert "retry-after" not in {key.lower() for key in missing.headers}
    assert store.reads == ["channels/test.json"]

    store.blobs["channels/test.json"] = release_manifest("prod")
    store.reads.clear()
    mislabeled = await http_client.get(f"{UPDATES}/test", headers=agent, params=query)
    assert mislabeled.status_code == 503, mislabeled.text
    assert mislabeled.headers["retry-after"] == "60"
    assert store.reads == ["channels/test.json"]
    assert store.signed == []

    store.blobs["channels/test.json"] = release_manifest("test")
    now += 60
    store.down = True
    down = await http_client.get(f"{UPDATES}/test", headers=agent, params=query)
    assert down.status_code == 503, down.text
    assert down.json()["detail"] == "update source unavailable"
    assert down.headers["retry-after"] == "60"
    assert "sig=" not in down.text
    assert store.signed == []

    now += 60
    store.down = False
    store.blobs["channels/test.json"] = b'{"version":'
    malformed = await http_client.get(f"{UPDATES}/test", headers=agent, params=query)
    assert malformed.status_code == 503, malformed.text
    assert malformed.headers["retry-after"] == "60"

    now += 60
    hostile = release_manifest("test")
    body = json.loads(hostile)
    body["artifacts"][0]["name"] = "../prod/checksums.txt"
    body["artifacts"][1]["sha256"] = "not-a-hash"
    body["artifacts"][2]["size"] = 0
    store.blobs["channels/test.json"] = json.dumps(body).encode()
    store.signed.clear()
    with caplog.at_level(logging.WARNING, logger="hypermesh_service.updates"):
        traversal = await http_client.get(f"{UPDATES}/test", headers=agent, params=query)
    assert traversal.status_code == 503, traversal.text
    assert traversal.json()["detail"] == "update source unavailable"
    assert "artifacts" not in traversal.text
    assert store.signed == []
    assert "manifest rejected reason=name" in caplog.text
    assert "sig=" not in caplog.text
    assert "../" not in caplog.text


@pytest.mark.asyncio
async def test_signing_failure_is_503_with_no_partial_body(
    http_client, app, agent, caplog: pytest.LogCaptureFixture
) -> None:
    store = loaded_store()
    store.fail_after_signs = 1
    wire(app, store)
    with caplog.at_level(logging.WARNING, logger="hypermesh_service.updates"):
        partial = await http_client.get(
            f"{UPDATES}/test", headers=agent, params=device_query()
        )
    assert partial.status_code == 503, partial.text
    assert partial.json() == {"detail": "update source unavailable"}
    assert "sig=" not in partial.text
    assert "testsignature" not in partial.text
    assert "https://" not in partial.text
    assert len(store.signed) == 1
    assert "unavailable reason=storage_unreachable" in caplog.text
    assert "sig=" not in caplog.text
    assert "testsignature" not in caplog.text


@pytest.mark.asyncio
async def test_failed_source_retries_do_not_consume_success_quota(http_client, app, agent):
    store = loaded_store()
    store.down = True
    now = 100
    wire(app, store, limit=1, quota_clock=lambda: now)
    first = await http_client.get(f"{UPDATES}/test", headers=agent, params=device_query())
    assert first.status_code == 503 and first.headers["retry-after"] == "60"
    now += 15
    cooling = await http_client.get(f"{UPDATES}/test", headers=agent, params=device_query())
    assert cooling.status_code == 503 and cooling.headers["retry-after"] == "45"
    assert store.reads == ["channels/test.json"]

    now += 45
    again = await http_client.get(f"{UPDATES}/test", headers=agent, params=device_query())
    assert again.status_code == 503 and again.headers["retry-after"] == "60"
    store.down = False
    now += 60
    recovered = await http_client.get(f"{UPDATES}/test", headers=agent, params=device_query())
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["channel"] == "test"
    assert "checksums.txt" in {row["name"] for row in recovered.json()["artifacts"]}
    assert store.reads == ["channels/test.json"] * 3
    limited = await http_client.get(f"{UPDATES}/test", headers=agent, params=device_query())
    assert limited.status_code == 429
    assert store.reads == ["channels/test.json"] * 3


@pytest.mark.asyncio
async def test_update_rate_limit_is_per_device(http_client, app, tenant_headers, agent) -> None:
    wire(app, loaded_store(), limit=1)
    query = device_query()
    first = await http_client.get(f"{UPDATES}/test", headers=agent, params=query)
    assert first.status_code == 200, first.text
    again = await http_client.get(f"{UPDATES}/test", headers=agent, params=query)
    assert again.status_code == 429, again.text
    assert int(again.headers["retry-after"]) >= 1
    assert "sig=" not in again.text

    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=as_operator(tenant_headers),
        json={
            "class_id": "nx-volume",
            "host_org_id": str(uuid.uuid4()),
            "serial": f"SEEED-NX-UPDATE-{uuid.uuid4().hex[:8]}",
            "lab": True,
            "path_a": {
                "sku": "Super J4012",
                "vendor": "Seeed",
                "module": "Orin NX 16GB",
                "intake_result": "accepted",
                "identity": "seeed-j4012-lab",
            },
        },
    )
    assert created.status_code == 201, created.text
    enrolled = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={"enroll_token": created.json()["issued_enroll_token"]},
    )
    assert enrolled.status_code == 200, enrolled.text
    other_id = uuid.UUID(enrolled.json()["device_id"])
    other = await http_client.get(
        f"{UPDATES}/test",
        headers=agent_headers(tenant_headers, enrolled.json()["device_secret"]),
        params=device_query(other_id),
    )
    assert other.status_code == 200, other.text


@pytest.mark.asyncio
async def test_github_test_archive(monkeypatch, tmp_path, http_client, app, agent, tenant_headers):
    from hypermesh_service.updates.source import resolve_agent_updates

    path = tmp_path / "test.json"
    monkeypatch.setenv("HYPERMESH_TEST_HOST_ARCHIVE", str(path))
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    monkeypatch.delenv("HYPERMESH_UPDATE_STORAGE_ACCOUNT", raising=False)
    manifest = json.loads(release_manifest("test"))
    manifest["artifacts"].append(dict(manifest["artifacts"][-1], name="hypermesh-agent_0.0.0_darwin_arm64"))
    for target in ("linux_arm64", "linux_amd64", "darwin_arm64"):
        manifest["artifacts"].append(dict(manifest["artifacts"][-1], name=f"hypermesh-deploy_0.0.0_{target}"))
    record = {"published_at": FIXED.isoformat(), "channel": manifest}
    (tmp_path / f"{TEST_RELEASE_ID}.json").write_text(json.dumps(record))
    path.write_text(json.dumps(record))
    runtime = resolve_agent_updates()
    monkeypatch.setattr(app.state, "agent_updates", runtime, raising=False)
    missing = await http_client.get(f"{UPDATES}/test", params=device_query(),
                                    headers={"X-Tenant-ID": tenant_headers["X-Tenant-ID"]})
    assert missing.status_code == 401
    result = await http_client.get(f"{UPDATES}/test", headers=agent, params=device_query())
    assert result.status_code == 200
    for artifact in result.json()["artifacts"]:
        assert artifact["url"] == (f"https://github.com/hyperme-sh/host/releases/download/"
                                   f"test-{TEST_RELEASE_ID}/{artifact['name']}")
    assert await runtime.source.channel_build("test") == (TEST_BUILD, FIXED)
    with pytest.raises(UpdateSourceUnavailable):
        await runtime.source.release("prod")
    await runtime.source.public_index("test")
    manifest["build"] += 1
    with pytest.raises(ManifestRejected):
        path.write_text(json.dumps(record))
        await runtime.source.release("test")
    manifest["release_id"] = f"{TEST_BUILD+1}-{COMMIT[:12]}"
    path.write_text(json.dumps(record))
    assert (await runtime.source.release("test")).build == TEST_BUILD + 1
    old = await runtime.source.public_artifact("test", TEST_RELEASE_ID, "release.json")
    assert old.endswith(f"/test-{TEST_RELEASE_ID}/release.json")
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "prod")
    with pytest.raises(UpdateSourceUnavailable):
        await resolve_agent_updates().source.release("test")
