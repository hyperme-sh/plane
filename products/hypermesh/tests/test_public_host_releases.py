"""First installation needs no existing host or tenant credential."""
import json
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from hypermesh_service.interfaces.api.bootstrap_routes import router
from hypermesh_service.updates.source import UpdateSource, is_manifest_blob
from test_agent_updates import FakeArtifactStore, release_manifest, TEST_RELEASE_ID

BASE = "/api/v1/hypermesh/public/host-releases"


def prepared():
    store = FakeArtifactStore()
    for channel in ("test", "prod"):
        meta = json.loads(release_manifest(channel))
        version = meta["version"]
        meta["artifacts"].extend(
            {"name": f"hypermesh-deploy_{version}_linux_{arch}", "sha256": "a"*64, "size": 100}
            for arch in ("arm64", "amd64")
        )
        store.blobs[f"channels/{channel}.json"] = json.dumps(meta).encode()
        store.blobs[f"{channel}/{meta['release_id']}/release.json"] = json.dumps(
            {key: value for key, value in meta.items() if key != "artifacts"}
        ).encode()
    app = FastAPI()
    app.state.agent_updates = SimpleNamespace(source=UpdateSource(store, sas_ttl=timedelta(minutes=10)))
    app.include_router(router, prefix="/api/v1")
    return app, store


@pytest.mark.asyncio
async def test_anonymous_channel_and_immutable_download():
    app, store = prepared()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as client:
        for channel, identity in (("test", TEST_RELEASE_ID), ("prod", "1.2.3")):
            response = await client.get(f"{BASE}/{channel}")
            assert response.status_code == 200
            assert set(response.json()) == {"channel", "version", "build", "commit", "release_id"}
            assert response.json()["release_id"] == identity
            assert not store.signed
        response = await client.get(f"{BASE}/test/{TEST_RELEASE_ID}/checksums.txt")
        assert response.status_code == 307
        assert "sp=r" in response.headers["location"]
        assert response.headers["cache-control"] == "no-store"
        assert store.signed[0][0] == f"test/{TEST_RELEASE_ID}/checksums.txt"
        for name in ("private.key", "agent.env", "releaseXjson", "hypermesh-deploy_9.9.9_linux_arm64"):
            response = await client.get(f"{BASE}/test/{TEST_RELEASE_ID}/{name}")
            assert response.status_code == 404
        assert len(store.signed) == 1


@pytest.mark.asyncio
async def test_unpublished_corrupt_and_unavailable_fail_closed():
    app, store = prepared()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as client:
        del store.blobs["channels/prod.json"]
        assert (await client.get(f"{BASE}/prod")).status_code == 204
        meta = json.loads(store.blobs["channels/test.json"])
        meta["artifacts"] = meta["artifacts"][:1]
        store.blobs["channels/test.json"] = json.dumps(meta).encode()
        assert (await client.get(f"{BASE}/test")).status_code == 503
        for raw in (b"[]", b"null", b"invalid", b'{"build":true}'):
            store.blobs[f"test/{TEST_RELEASE_ID}/release.json"] = raw
            assert (await client.get(f"{BASE}/test/{TEST_RELEASE_ID}/release.json")).status_code == 503
        store.down = True
        response = await client.get(f"{BASE}/test")
        assert response.status_code == 503
        assert "storage_unreachable" not in response.text
        assert not store.signed


def test_storage_read_scope():
    assert is_manifest_blob("channels/test.json")
    assert is_manifest_blob(f"test/{TEST_RELEASE_ID}/release.json")
    assert is_manifest_blob("prod/1.2.3/release.json")
    for name in ("test/../../secret/release.json", "prod/1.2.3/private.key", "channels/private.json"):
        assert not is_manifest_blob(name)


@pytest.mark.asyncio
async def test_signed_multiplatform_artifact_names_are_exactly_scoped():
    app, store = prepared()
    version = json.loads(store.blobs["channels/test.json"])["version"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as client:
        for name in (f"hypermesh-deploy_{version}_darwin_arm64", f"hypermesh-agent_{version}_darwin_arm64", "platforms.json"):
            response = await client.get(f"{BASE}/test/{TEST_RELEASE_ID}/{name}")
            assert response.status_code == 307
            assert store.signed[-1][0] == f"test/{TEST_RELEASE_ID}/{name}"
            assert response.headers["cache-control"] == "no-store"
        for name in (f"hypermesh-deploy_{version}_darwin_amd64", f"hypermesh-agent_{version}_linux_armv7", "platforms.json.bak", "private.key", "hypermesh-deploy_99.99.99_darwin_arm64"):
            assert (await client.get(f"{BASE}/test/{TEST_RELEASE_ID}/{name}")).status_code == 404
    assert len(store.signed) == 3
