"""Physical budgets include pending blocks and recoverable versions."""

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from hypermesh_service.private_models import operations_worker as worker
from hypermesh_service.private_models.upload_broker import block_id


class API:
    def __init__(self, path):
        self.path = path
        self.posts = []

    async def get(self, *args, **kwargs):
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"declared_files": {self.path: 10}, "deletion_revisions": []},
        )

    async def post(self, path, **kwargs):
        self.posts.append((path, kwargs))
        return SimpleNamespace(
            raise_for_status=lambda: None, json=lambda: {"allowed": False}
        )


async def inventory(blocks, deleted=False, etag=None):
    tenant = uuid.uuid4()
    path = f"uploads/{tenant}/{uuid.uuid4()}/0000"
    api = API(path)

    async def blobs(**kwargs):
        yield SimpleNamespace(
            name=path,
            etag=etag,
            size=20 if deleted else 0,
            version_id="old" if deleted else None,
            deleted=deleted,
            creation_time=datetime.now(UTC),
        )

    async def get_blocks(**kwargs):
        return [], blocks

    async def messages(**kwargs):
        for message in []:
            yield message

    container = SimpleNamespace(
        list_blobs=blobs,
        get_blob_client=lambda *a, **kw: SimpleNamespace(get_block_list=get_blocks),
    )
    service = SimpleNamespace(
        account_name="privateaccount", get_container_client=lambda name: container
    )
    result = await worker.maintain(
        api, service, SimpleNamespace(peek_messages=messages), {tenant}
    )
    return result, api


async def test_staged_bytes_count_against_physical_budget():
    result, api = await inventory([SimpleNamespace(id=block_id(0), size=10)])
    assert result["physical_bytes"] == 10
    assert api.posts[-1][1]["json"]["physical_bytes"] == 10


async def test_deleted_recoverable_versions_still_consume_budget():
    result, api = await inventory([], deleted=True)
    assert result["physical_bytes"] == 20
    assert not any(path == "cleanup-claim" for path, _ in api.posts)


@pytest.mark.parametrize(
    "blocks",
    [
        [SimpleNamespace(id=block_id(1), size=10)],
        [SimpleNamespace(id=block_id(0), size=11)],
        [SimpleNamespace(id="arbitrary", size=10)],
    ],
)
async def test_invalid_staged_inventory_never_reports_healthy(blocks):
    with pytest.raises(ValueError, match="inventory_invalid"):
        await inventory(blocks)


@pytest.mark.parametrize("weights", ["gone", "recoverable", "live"])
async def test_lock_markers_are_reclaimed_while_only_recoverable_data_remains(
    weights,
):
    from datetime import timedelta
    from unittest.mock import AsyncMock

    tenant, revision = uuid.uuid4(), uuid.uuid4()
    path = f"uploads/{tenant}/{revision}/0000"
    marker = SimpleNamespace(
        name="locks/" + path,
        size=0,
        version_id="mutex-v1",
        deleted=False,
        creation_time=datetime.now(UTC) - timedelta(hours=26),
        etag="etag",
    )
    api = API(path)

    async def post(route, **kwargs):
        api.posts.append((route, kwargs))
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {
                "allowed": kwargs["json"]["lock_marker"],
                "path": marker.name,
                "container": "quarantine",
                "account": "privateaccount",
            },
        )

    api.post = post

    async def blobs(**kwargs):
        yield marker
        if weights != "gone":
            yield SimpleNamespace(
                name=path, size=10, version_id="data-v1", deleted=weights == "recoverable",
                creation_time=datetime.now(UTC), etag="data",
            )

    async def messages(**kwargs):
        for message in []:
            yield message

    delete = AsyncMock()
    container = SimpleNamespace(
        list_blobs=blobs,
        get_blob_client=lambda *a, **kw: SimpleNamespace(delete_blob=delete),
    )
    service = SimpleNamespace(
        account_name="privateaccount", get_container_client=lambda name: container
    )
    await worker.maintain(
        api, service, SimpleNamespace(peek_messages=messages), {tenant}
    )
    if weights == "live":
        delete.assert_not_called()
    else:
        delete.assert_awaited_once()
        claim = next(
            body["json"] for route, body in api.posts if route == "cleanup-claim"
        )
        assert claim["lock_marker"] is True and claim["version_id"] == "mutex-v1"


async def test_cleanup_does_not_release_reservation_until_version_disappears():
    from unittest.mock import AsyncMock

    tenant, revision = uuid.uuid4(), uuid.uuid4()
    path = f"uploads/{tenant}/{revision}/0000"
    api = API(path)
    versions = [
        SimpleNamespace(
            name=path,
            size=10,
            version_id="old",
            deleted=False,
            creation_time=datetime.now(UTC),
            etag="etag",
        )
    ]

    async def blobs(**kwargs):
        for blob in versions:
            yield blob

    async def get(*args, **kwargs):
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {
                "declared_files": {path: 10},
                "deletion_revisions": [str(revision)],
            },
        )

    async def post(route, **kwargs):
        api.posts.append((route, kwargs))
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {
                "allowed": True,
                "path": path,
                "container": "quarantine",
                "account": "privateaccount",
            },
        )

    api.get, api.post = get, post
    delete = AsyncMock()
    container = SimpleNamespace(
        list_blobs=blobs,
        get_blob_client=lambda *a, **kw: SimpleNamespace(delete_blob=delete),
    )
    service = SimpleNamespace(
        account_name="privateaccount", get_container_client=lambda name: container
    )

    async def messages(**kwargs):
        for message in []:
            yield message

    queue = SimpleNamespace(peek_messages=messages)
    await worker.maintain(api, service, queue, {tenant})
    delete.assert_awaited_once()
    assert not any(route.endswith("cleanup-complete") for route, _ in api.posts)
    versions[0].deleted = True
    api.posts.clear()
    await worker.maintain(api, service, queue, {tenant})
    assert not any(route.endswith("cleanup-complete") for route, _ in api.posts)
    versions.clear()
    api.posts.clear()
    await worker.maintain(api, service, queue, {tenant})
    assert any(route.endswith("cleanup-complete") for route, _ in api.posts)


async def test_committed_blob_without_version_never_reports_healthy():
    with pytest.raises(ValueError, match="committed_version_missing"):
        await inventory([], etag="committed-etag")


async def test_staged_block_reads_are_concurrent_and_retry_reads_fresh_inventory(monkeypatch):
    tenant, revision = uuid.uuid4(), uuid.uuid4()
    paths = [f"uploads/{tenant}/{revision}/{index:04d}" for index in range(40)]
    api = API(paths[0])

    async def get(*args, **kwargs):
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"declared_files": dict.fromkeys(paths, 10), "deletion_revisions": []},
        )

    api.get = get
    created = datetime.now(UTC)

    async def blobs(**kwargs):
        for path in paths:
            yield SimpleNamespace(name=path, etag=None, size=0, version_id=None, deleted=False, creation_time=created)

    active, peak, reads = 0, 0, []
    slow = {"on": True}

    def blob_client(name, **kwargs):
        async def get_blocks(**kw):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            reads.append(name)
            try:
                await asyncio.sleep(60 if slow["on"] and len(reads) > 20 else 0)
            finally:
                active -= 1
            return [], [SimpleNamespace(id=block_id(0), size=10)]
        return SimpleNamespace(get_block_list=get_blocks)

    container = SimpleNamespace(list_blobs=blobs, get_blob_client=blob_client)
    service = SimpleNamespace(account_name="privateaccount", get_container_client=lambda name: container)

    async def messages(**kwargs):
        for message in []:
            yield message

    queue = SimpleNamespace(peek_messages=messages)
    cache = {}
    monkeypatch.setattr(worker, "STAGED_DEADLINE_SECONDS", 0.2)
    with pytest.raises(ValueError, match="inventory_incomplete"):
        await worker.maintain(api, service, queue, {tenant}, staged_cache=cache)
    assert peak <= worker.STAGED_CONCURRENCY
    assert not any(route == "storage-health" for route, _ in api.posts)
    assert 0 < len(cache) < len(paths)
    slow["on"] = False
    reads.clear()
    result = await worker.maintain(api, service, queue, {tenant}, staged_cache=cache)
    # Every blob must be reread before a fresh healthy observation.
    assert len(reads) == len(paths)
    assert result["physical_bytes"] == 10 * len(paths)


async def test_revision_completes_only_after_mutex_versions_are_gone():
    tenant, revision = uuid.uuid4(), uuid.uuid4()
    path = f"uploads/{tenant}/{revision}/0000"
    api = API(path)

    async def get(*args, **kwargs):
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"declared_files": {path: 10}, "deletion_revisions": [str(revision)]},
        )

    api.get = get
    recoverable = [SimpleNamespace(name="locks/" + path, etag="e", size=0, version_id="m1", deleted=True, creation_time=datetime.now(UTC))]

    async def blobs(**kwargs):
        for item in recoverable:
            yield item

    async def messages(**kwargs):
        for message in []:
            yield message

    container = SimpleNamespace(list_blobs=blobs)
    service = SimpleNamespace(account_name="privateaccount", get_container_client=lambda name: container)
    queue = SimpleNamespace(peek_messages=messages)
    await worker.maintain(api, service, queue, {tenant})
    assert not any(route.endswith("cleanup-complete") for route, _ in api.posts)
    recoverable.clear()
    await worker.maintain(api, service, queue, {tenant})
    assert any(route.endswith("cleanup-complete") for route, _ in api.posts)


async def test_growing_staged_blob_is_reread_for_every_health_observation():
    created = datetime.now(UTC)
    declared = 50_000_000_000
    blob = SimpleNamespace(name="uploads/t/r/0000", creation_time=created)
    reads = []

    def client(name, **kwargs):
        async def blocks(**kw):
            reads.append(name)
            return [], [SimpleNamespace(id=block_id(i), size=worker.BLOCK_BYTES) for i in range(len(reads))]
        return SimpleNamespace(get_block_list=blocks)

    container = SimpleNamespace(get_blob_client=client)
    cache = {}
    first = await worker.read_staged_blocks(container, [(blob, declared)], cache)
    second = await worker.read_staged_blocks(container, [(blob, declared)], cache)
    assert first == worker.BLOCK_BYTES
    assert second == 2 * worker.BLOCK_BYTES
    assert len(reads) == 2


async def test_expired_staged_blob_cleanup_uses_file_mutex_and_keeps_inventory_budget(monkeypatch):
    from contextlib import asynccontextmanager
    from datetime import timedelta
    from hypermesh_service.private_models import upload_broker
    tenant, revision = uuid.uuid4(), uuid.uuid4()
    path = f"uploads/{tenant}/{revision}/0000"
    blob = SimpleNamespace(name=path, size=0, version_id=None, deleted=False, etag=None,
                           creation_time=datetime.now(UTC) - timedelta(days=3))
    events = []
    async def blocks(**kwargs):
        return [], [SimpleNamespace(id=block_id(0), size=10)]
    async def delete(**kwargs):
        events.append("delete")
    base = SimpleNamespace(get_block_list=blocks, delete_blob=delete)
    @asynccontextmanager
    async def locked(service, spec):
        assert spec == {"container": "quarantine", "path": path}
        events.append("lock")
        yield base
        events.append("unlock")
    monkeypatch.setattr(upload_broker, "file_lock", locked)
    async def blobs(**kwargs):
        yield blob
    async def messages(**kwargs):
        for item in []:
            yield item
    container = SimpleNamespace(list_blobs=blobs, get_blob_client=lambda *args, **kwargs: base)
    service = SimpleNamespace(account_name="privateaccount", get_container_client=lambda name: container)
    api = API(path)
    original = api.post
    async def post(route, **kwargs):
        if route == "cleanup-claim":
            assert kwargs["json"]["version_id"] is None
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
                "allowed": True, "path": path, "container": "quarantine", "account": "privateaccount"})
        return await original(route, **kwargs)
    api.post = post
    report = await worker.maintain(api, service, SimpleNamespace(peek_messages=messages), {tenant})
    assert events == ["lock", "delete", "unlock"]
    assert report["physical_bytes"] == 10


async def test_undeclared_committed_version_refreshes_plan_and_never_reports_healthy():
    tenant, revision = uuid.uuid4(), uuid.uuid4()
    path = f"uploads/{tenant}/{revision}/0000"
    api = API(path)
    reads = []
    async def get(*args, **kwargs):
        reads.append(kwargs)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            "declared_files": {}, "deletion_revisions": []})
    api.get = get
    async def blobs(**kwargs):
        yield SimpleNamespace(name=path, size=10, version_id="v1", deleted=False,
                              creation_time=datetime.now(UTC), etag="etag")
    async def messages(**kwargs):
        for item in []:
            yield item
    service = SimpleNamespace(account_name="privateaccount", get_container_client=lambda name: SimpleNamespace(list_blobs=blobs))
    with pytest.raises(ValueError, match="model_inventory_undeclared"):
        await worker.maintain(api, service, SimpleNamespace(peek_messages=messages), {tenant})
    assert len(reads) == 2
    assert not any(route == "storage-health" for route, _ in api.posts)
