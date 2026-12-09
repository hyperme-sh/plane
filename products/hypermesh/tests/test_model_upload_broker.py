"""Browser writes stay bounded even with a malicious or repeatedly replayed uploader."""

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from azure.core import MatchConditions
from azure.core.exceptions import ResourceNotFoundError
from hypermesh_service.private_models import upload_broker as broker


class Blob:
    def __init__(self):
        self.blocks = {}
        self.commits = 0
        self.data = None
        self.metadata = {}

    async def get_blob_properties(self, **kwargs):
        if self.data is None:
            raise ResourceNotFoundError("Not committed")
        return SimpleNamespace(size=len(self.data), metadata=self.metadata)

    async def stage_block(self, block, data, *, length, **kwargs):
        assert len(data) == length
        self.blocks[block] = data

    async def commit_block_list(
        self, ids, *, metadata, etag, match_condition, **kwargs
    ):
        assert etag == "*" and match_condition == MatchConditions.IfMissing
        self.commits += 1
        self.data = b"".join(self.blocks[block] for block in ids)
        self.metadata = metadata


@pytest.fixture
async def ingress(monkeypatch):
    monkeypatch.setenv("HYPERMESH_MODEL_UPLOAD_ORIGINS", "https://portal.hyperme.sh")
    monkeypatch.setattr(broker, "BLOCK_BYTES", 4)
    revision = uuid.uuid4()
    blob = Blob()
    spec = {"size_bytes": 10, "sha256": "a" * 64}

    async def scope(*args):
        return spec

    @asynccontextmanager
    async def storage():
        yield None

    @asynccontextmanager
    async def lock(service, spec):
        yield blob

    @asynccontextmanager
    async def slot(request):
        yield

    monkeypatch.setattr(broker, "upload_slot", slot)
    monkeypatch.setattr(broker, "storage_slot", slot)
    monkeypatch.setattr(broker, "scope", scope)
    monkeypatch.setattr(broker, "storage", storage)
    monkeypatch.setattr(broker, "file_lock", lock)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=broker.create_app()),
        base_url="https://uploads.hyperme.sh",
    ) as client:
        yield client, f"/v1/uploads/{revision}/files/0", blob


async def test_repeated_fixed_blocks_resume_without_creating_versions(ingress):
    client, path, blob = ingress
    for _ in range(4):
        assert (
            await client.put(path + "/blocks/0", content=b"abcd")
        ).status_code == 200
    assert len(blob.blocks) == 1
    assert (await client.put(path + "/blocks/1", content=b"efgh")).status_code == 200
    assert (await client.put(path + "/blocks/2", content=b"ij")).status_code == 200
    for _ in range(4):
        assert (await client.post(path + "/commit")).status_code == 200
    assert blob.data == b"abcdefghij" and blob.commits == 1
    # A racing or stale retry after commit cannot stage extra private bytes.
    assert (await client.put(path + "/blocks/0", content=b"wxyz")).status_code == 200
    assert blob.blocks[broker.block_id(0)] == b"abcd"


@pytest.mark.parametrize(
    "part,body", [(3, b"abcd"), (-1, b"abcd"), (0, b"abcdef"), (2, b"abcd")]
)
async def test_manifest_bounds_reject_extra_blocks_and_oversized_bodies(
    ingress, part, body
):
    client, path, blob = ingress
    assert (await client.put(path + f"/blocks/{part}", content=body)).status_code == 413
    assert not blob.blocks and blob.commits == 0


async def test_false_length_header_cannot_bypass_stream_limit(ingress):
    client, path, blob = ingress
    response = await client.put(
        path + "/blocks/0", content=b"abcde", headers={"Content-Length": "4"}
    )
    assert response.status_code == 413 and not blob.blocks


def test_upload_grant_has_one_purpose_and_no_storage_credential(monkeypatch):
    monkeypatch.setenv("HYPERMESH_MODEL_UPLOAD_BROKER_KEY", "b" * 32)
    monkeypatch.setenv(
        "HYPERMESH_MODEL_UPLOAD_BROKER_URL", "https://uploads.hyperme.sh"
    )
    row = SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        owner_sub="owner",
        manifest=[{"name": "weights.gguf"}],
    )
    file = broker.grants(row, datetime.now(UTC) + timedelta(minutes=10))[0]
    assert file.upload_url.startswith("https://uploads.hyperme.sh/v1/")
    assert (
        "blob.core.windows.net" not in file.upload_url and "sig=" not in file.upload_url
    )
    assert broker.decode(file.upload_token)["revision"] == str(row.id)
    assert file.upload_token not in repr(file)
    with pytest.raises(Exception, match="invalid or expired"):
        broker.decode(file.upload_token[:-1] + "x")
    monkeypatch.setenv("HYPERMESH_MODEL_OPERATIONS_TOKEN", "b" * 32)
    with pytest.raises(Exception, match="unavailable"):
        broker.grants(row, datetime.now(UTC) + timedelta(minutes=10))


async def test_one_owner_cannot_fill_all_broker_slots(monkeypatch):
    from fastapi import HTTPException

    monkeypatch.setattr(
        broker, "decode", lambda token: {"tenant": "tenant", "owner": token}
    )
    broker.traffic.clear()
    broker.inflight.clear()
    first = SimpleNamespace(headers={"Authorization": "Bearer one"})
    other = SimpleNamespace(headers={"Authorization": "Bearer two"})
    async with broker.upload_slot(first), broker.upload_slot(first):
        with pytest.raises(HTTPException) as error:
            async with broker.upload_slot(first):
                pytest.fail("Owner exceeded its concurrency cap")
        assert error.value.status_code == 429
        async with broker.upload_slot(other):
            assert broker.inflight[("tenant", "two")] == 1
    assert not broker.inflight


async def test_two_slow_owners_leave_storage_capacity_for_another_tenant(monkeypatch):
    monkeypatch.setattr(
        broker, "decode", lambda token: {"tenant": token, "owner": token}
    )
    broker.traffic.clear()
    broker.inflight.clear()
    broker.writing.clear()
    first, second, third = [
        SimpleNamespace(headers={"Authorization": f"Bearer {token}"})
        for token in ("one", "two", "three")
    ]
    async with (
        broker.upload_slot(first),
        broker.upload_slot(first),
        broker.upload_slot(second),
        broker.upload_slot(second),broker.upload_slot(third), broker.storage_slot(third)
    ):
        assert broker.writing == {"three": True}
    assert not broker.inflight and not broker.writing


async def test_storage_admission_limits_each_tenant_and_bounds_wait(monkeypatch):
    import asyncio

    from fastapi import HTTPException

    monkeypatch.setattr(
        broker, "decode", lambda token: {"tenant": token, "owner": token}
    )
    broker.writing.clear()
    monkeypatch.setattr(broker, "slots", asyncio.Semaphore(1))
    first, second = [
        SimpleNamespace(headers={"Authorization": f"Bearer {token}"})
        for token in ("one", "two")
    ]
    async with broker.storage_slot(first):
        with pytest.raises(HTTPException) as same:
            async with broker.storage_slot(first):
                pytest.fail("same tenant occupied another storage slot")
        assert same.value.status_code == 429
        with pytest.raises(HTTPException) as full:
            async with broker.storage_slot(second):
                pytest.fail("storage wait was not bounded")
        assert full.value.status_code == 503
    assert not broker.writing


async def test_file_lock_uses_the_container_named_by_the_authorized_scope():
    seen = []

    class Lease:
        async def release(self, **kwargs):
            pass

    class Marker:
        async def upload_blob(self, *args, **kwargs):
            pass

        async def acquire_lease(self, **kwargs):
            return Lease()

    class Service:
        def get_blob_client(self, container, path):
            seen.append(container)
            return Marker()

    async with broker.file_lock(Service(), {"container": "model-quarantine", "path": "uploads/x"}):
        pass
    assert seen == ["model-quarantine", "model-quarantine"]


async def test_scope_accepts_only_the_configured_quarantine_container(monkeypatch):
    revision = uuid.uuid4()
    tenant = uuid.uuid4()
    path = broker.blob_path(tenant, revision, 0)
    monkeypatch.setenv("HYPERMESH_MODEL_STORAGE_ACCOUNT", "modeltest")
    monkeypatch.setenv("HYPERMESH_MODEL_UPLOAD_AUTHORIZATION_URL", "https://api.example.test/authorize")
    monkeypatch.setenv("HYPERMESH_MODEL_UPLOAD_BROKER_KEY", "b" * 32)
    monkeypatch.setattr(
        broker, "decode",
        lambda token: {"revision": str(revision), "file": 0, "tenant": str(tenant)},
    )
    container = {"name": "model-quarantine"}

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            return httpx.Response(200, json={
                "account": "modeltest", "container": container["name"], "path": path,
                "size_bytes": 10, "sha256": "a" * 64,
            })

    monkeypatch.setattr(broker.httpx, "AsyncClient", Client)
    request = SimpleNamespace(headers={"Authorization": "Bearer grant"})
    monkeypatch.setenv("HYPERMESH_MODEL_QUARANTINE_CONTAINER", "model-quarantine")
    assert (await broker.scope(request, revision, 0))["container"] == "model-quarantine"
    container["name"] = "quarantine"
    with pytest.raises(HTTPException):
        await broker.scope(request, revision, 0)
