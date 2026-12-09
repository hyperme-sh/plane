"""Worker boundaries: exact versions, conditional reads and durable queue retry."""

import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from azure.core import MatchConditions
from hypermesh_service.private_models.worker import consume_once, inspect_job
from test_model_inspection import gguf


def source(data):
    return {
        "claim_id": "claim",
        "storage_container": "quarantine",
        "files": [
            {
                "name": "weights.gguf",
                "blob_path": "uploads/tenant/revision/0000",
                "version_id": "sealed-version",
                "etag": '"sealed-etag"',
                "size_bytes": len(data),
                "expected_sha256": hashlib.sha256(data).hexdigest(),
            }
        ],
    }


async def test_inspector_reads_only_sealed_version_and_hashes_stream():
    data = gguf()

    async def chunks():
        yield data[:20]
        yield data[20:]

    client = SimpleNamespace(
        download_blob=AsyncMock(return_value=SimpleNamespace(chunks=chunks))
    )
    service = SimpleNamespace(get_blob_client=lambda container, path, **kwargs: client)
    calls = []

    def get_blob(container, path, **kwargs):
        calls.append((container, path, kwargs))
        return client

    service.get_blob_client = get_blob
    result = await inspect_job(source(data), service)
    assert calls == [
        ("quarantine", "uploads/tenant/revision/0000", {"version_id": "sealed-version"})
    ]
    client.download_blob.assert_awaited_once_with(
        etag='"sealed-etag"',
        match_condition=MatchConditions.IfNotModified,
        max_concurrency=1,
    )
    assert result["status"] == "detected"
    assert result["files"][0]["sha256"] == hashlib.sha256(data).hexdigest()
    assert result["tensor_count"] == 1 and result["weights_bytes"] == 4


async def test_unsupported_bundle_never_reads_storage():
    job = source(b"data")
    job["files"].append({"name": "run.py"})
    assert (await inspect_job(job, None))["status"] == "unsupported"


@pytest.mark.parametrize(
    "failure", ["malformed", "api", "auth", "terminal", "forbidden", "success"]
)
async def test_queue_deletes_only_after_durable_api_acceptance(failure):
    import json
    import uuid

    from test_model_inspection_postgres import event

    message = SimpleNamespace(
        id="message",
        dequeue_count=2,
        content="bad"
        if failure == "malformed"
        else json.dumps(event(uuid.uuid4(), str(uuid.uuid4()))),
    )

    async def messages(**kwargs):
        assert kwargs == {"messages_per_page": 32, "visibility_timeout": 7860}
        yield message

    queue = SimpleNamespace(receive_messages=messages, delete_message=AsyncMock())
    response = httpx.Response(
        503
        if failure == "api"
        else 401
        if failure == "auth"
        else 403
        if failure == "forbidden"
        else 409
        if failure == "terminal"
        else 200,
        request=httpx.Request("POST", "https://plane.test/scan-results"),
    )
    api = SimpleNamespace(post=AsyncMock(return_value=response))
    await consume_once(queue, api)
    assert queue.delete_message.await_count == (0 if failure in {"api", "auth"} else 1)
    assert api.post.await_count == (0 if failure == "malformed" else 1)


async def test_broken_tenant_does_not_starve_later_inspections(monkeypatch):
    import uuid

    from hypermesh_service.private_models import worker

    tenants = [uuid.uuid4(), uuid.uuid4()]
    claims = {tenant: uuid.uuid4() for tenant in tenants}
    original = dict(claims)
    visited = []

    async def inspect(api, credential, tenant_id, claim_id):
        visited.append((tenant_id, claim_id))
        if tenant_id == tenants[0]:
            raise ValueError("inspection_storage_binding")

    monkeypatch.setattr(worker, "inspect_once", inspect)
    await worker.inspect_tenants(None, None, tenants, claims)
    await worker.inspect_tenants(None, None, tenants, claims)
    assert [tenant for tenant, _ in visited] == tenants * 2
    assert claims[tenants[0]] == original[tenants[0]]
    assert claims[tenants[1]] != original[tenants[1]]


async def test_worker_records_bounded_storage_failures_without_advancing_claim(
    monkeypatch,
):
    import uuid

    from hypermesh_service.private_models import worker

    tenant, claim_id = uuid.uuid4(), uuid.uuid4()
    job = {
        "revision_id": str(uuid.uuid4()),
        "claim_id": str(claim_id),
        "storage_account": "oldaccount",
        "storage_container": "quarantine",
    }
    monkeypatch.setenv("HYPERMESH_MODEL_STORAGE_ACCOUNT", "modeltest")
    monkeypatch.setenv("HYPERMESH_MODEL_QUARANTINE_CONTAINER", "quarantine")
    posts = []

    async def post(path, **kwargs):
        posts.append((path, kwargs))
        body = (
            job
            if path == "inspection-jobs/claim"
            else {"status": "failed" if len(posts) >= 6 else "retry"}
        )
        return httpx.Response(
            200, json=body, request=httpx.Request("POST", "https://plane.test/" + path)
        )

    api = SimpleNamespace(post=post)
    assert await worker.inspect_once(api, None, tenant, claim_id) is False
    assert await worker.inspect_once(api, None, tenant, claim_id) is False
    assert await worker.inspect_once(api, None, tenant, claim_id) is True
    failures = [
        kwargs["json"] for path, kwargs in posts if path.endswith("inspection-failure")
    ]
    assert len({body["attempt_id"] for body in failures}) == 3
    assert all(
        body["claim_id"] == str(claim_id) and body["reason"] == "storage_binding"
        for body in failures
    )


async def test_scan_batch_is_bounded_and_interleaves_tenants():
    import json
    import uuid

    from test_model_inspection_postgres import event

    tenants = [uuid.uuid4(), uuid.uuid4()]
    messages = [
        SimpleNamespace(
            id=str(i),
            dequeue_count=1,
            content=json.dumps(event(tenants[0 if i < 31 else 1], str(uuid.uuid4()))),
        )
        for i in range(40)
    ]

    async def receive(**kwargs):
        for message in messages:
            yield message

    visited = []

    async def post(path, json):
        visited.append(json["data"]["blobUri"].split("/")[5])
        return httpx.Response(
            200, request=httpx.Request("POST", "https://plane.test/scan-results")
        )

    queue = SimpleNamespace(receive_messages=receive, delete_message=AsyncMock())
    assert await consume_once(queue, SimpleNamespace(post=post)) == 32
    assert queue.delete_message.await_count == 32
    assert visited[:2] == [str(tenants[0]), str(tenants[1])]


async def test_malformed_event_in_batch_does_not_discard_valid_scan_result():
    import json
    import uuid

    from test_model_inspection_postgres import event

    message = SimpleNamespace(
        id="mixed",
        dequeue_count=1,
        content=json.dumps(
            [
                {"eventType": "future-unrecognized-event"},
                event(uuid.uuid4(), str(uuid.uuid4())),
            ]
        ),
    )

    async def receive(**kwargs):
        yield message

    queue = SimpleNamespace(receive_messages=receive, delete_message=AsyncMock())
    api = SimpleNamespace(
        post=AsyncMock(
            return_value=httpx.Response(
                200, request=httpx.Request("POST", "https://plane.test")
            )
        )
    )
    assert await consume_once(queue, api) == 1
    assert api.post.await_count == 1


async def test_short_scheduling_uri_does_not_discard_later_valid_scan():
    import json
    import uuid

    from test_model_inspection_postgres import event

    first = event(uuid.uuid4(), str(uuid.uuid4()))
    first["data"]["blobUri"] = "https://modeltest.blob.core.windows.net/short"
    second = event(uuid.uuid4(), str(uuid.uuid4()))

    async def receive(**kwargs):
        yield SimpleNamespace(
            id="short-path", dequeue_count=1, content=json.dumps([first, second])
        )

    queue = SimpleNamespace(receive_messages=receive, delete_message=AsyncMock())
    api = SimpleNamespace(
        post=AsyncMock(
            return_value=httpx.Response(
                200, request=httpx.Request("POST", "https://plane.test")
            )
        )
    )
    assert await consume_once(queue, api) == 1
    assert api.post.await_count == 2


async def test_large_event_batch_uses_bounded_parallel_delivery():
    import asyncio
    import json
    import uuid

    from test_model_inspection_postgres import event

    async def receive(**kwargs):
        yield SimpleNamespace(
            id="large",
            dequeue_count=1,
            content=json.dumps(
                [event(uuid.uuid4(), str(uuid.uuid4())) for _ in range(64)]
            ),
        )

    active = peak = completed = 0

    async def post(path, json):
        nonlocal active, peak, completed
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        completed += 1
        active -= 1
        return httpx.Response(200, request=httpx.Request("POST", "https://plane.test"))

    queue = SimpleNamespace(receive_messages=receive, delete_message=AsyncMock())
    assert await consume_once(queue, SimpleNamespace(post=post)) == 1
    assert completed == 64 and 1 < peak <= 8
    queue.delete_message.assert_awaited_once()


async def test_full_scan_page_has_time_for_every_bounded_request_wave(monkeypatch):
    import json
    import uuid
    from contextlib import asynccontextmanager

    from hypermesh_service.private_models import worker
    from test_model_inspection_postgres import event

    deadlines = []
    @asynccontextmanager
    async def deadline(seconds):
        deadlines.append(seconds)
        yield
    monkeypatch.setattr(worker.asyncio, "timeout", deadline)
    messages = [SimpleNamespace(id=str(i), dequeue_count=1,
        content=json.dumps([event(uuid.uuid4(), str(uuid.uuid4())) for _ in range(64)]))
        for i in range(32)]
    async def receive(**kwargs):
        assert kwargs["visibility_timeout"] > worker.SCAN_BATCH_TIMEOUT
        for message in messages:
            yield message
    api = SimpleNamespace(post=AsyncMock(return_value=httpx.Response(
        200, request=httpx.Request("POST", "https://plane.test/scan-results"))))
    queue = SimpleNamespace(receive_messages=receive, delete_message=AsyncMock())
    assert await consume_once(queue, api) == 32
    assert api.post.await_count == 2048
    assert deadlines[0] > 2048 / 8 * 30
    assert deadlines.count(30) == 2048
