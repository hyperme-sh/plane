"""Authoritative scan and worker HTTP gates on real PostgreSQL."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from hypermesh_service.models import HypermeshModelRevision
from hypermesh_service.private_models import scan_routes
from hypermesh_service.private_models.storage import blob_path
from test_private_model_upload_postgres import account, created
from test_private_model_upload_postgres import plane as plane  # noqa: PLC0414

pytestmark = pytest.mark.integration
INTERNAL = "/api/v1/hypermesh/internal/private-models"
PUBLIC = "/api/v1/hypermesh/private-models"
TOPIC = (
    "/subscriptions/test/resourceGroups/test/providers/Microsoft.EventGrid/topics/scans"
)
SCAN = {"X-Model-Scan-Token": "s" * 32}
INSPECTION = {"X-Model-Inspection-Token": "i" * 32}


@pytest.fixture
async def scanner_plane(plane, monkeypatch):
    client, maker, _ = plane
    client._transport.app.include_router(scan_routes.router, prefix="/api/v1")
    monkeypatch.setattr(scan_routes, "get_session_maker", lambda: maker)
    monkeypatch.setenv("HYPERMESH_MODEL_SCAN_TOKEN", "s" * 32)
    monkeypatch.setenv("HYPERMESH_MODEL_INSPECTION_TOKEN", "i" * 32)
    monkeypatch.setenv("HYPERMESH_MODEL_SCAN_TOPIC_ID", TOPIC)
    yield plane


def event(tenant, revision, *, result="No threats found", etag="etag-1", sha="a" * 64):
    return {
        "id": str(uuid.uuid4()),
        "topic": TOPIC,
        "eventType": "Microsoft.Security.MalwareScanningResult",
        "dataVersion": "1.0",
        "data": {
            "correlationId": str(uuid.uuid4()),
            "blobUri": f"https://modeltest.blob.core.windows.net/quarantine/{blob_path(tenant, uuid.UUID(revision), 0)}",
            "eTag": etag,
            "scanFinishedTimeUtc": datetime.now(UTC).isoformat(),
            "scanResultType": result,
            "scanResultDetails": {"sha256": sha},
        },
    }


async def setup(scanner_plane, *, seal=True):
    client, maker, storage = scanner_plane
    headers, tenant, _, _ = await account(maker)
    revision = await created(client, headers)
    storage.files[blob_path(tenant, uuid.UUID(revision), 0)] = {
        "version_id": "version-1",
        "etag": '"etag-1"',
        "size_bytes": 10,
    }
    if seal:
        assert (
            await client.post(f"{PUBLIC}/{revision}/complete", headers=headers)
        ).status_code == 200
    return headers, tenant, revision


async def claim(client, tenant, claim_id=None):
    return await client.post(
        INTERNAL + "/inspection-jobs/claim",
        headers=INSPECTION,
        json={"tenant_id": str(tenant), "claim_id": str(claim_id or uuid.uuid4())},
    )


async def test_scan_before_seal_is_durable_and_inspection_needs_all_gates(
    scanner_plane,
):
    client, _, _ = scanner_plane
    headers, tenant, revision = await setup(scanner_plane, seal=False)
    body = event(tenant, revision)
    assert (await claim(client, tenant)).json() is None
    assert (
        await client.post(INTERNAL + "/scan-results", headers=headers, json=body)
    ).status_code == 401
    assert (
        await client.post(INTERNAL + "/scan-results", headers=INSPECTION, json=body)
    ).status_code == 401
    accepted = await client.post(INTERNAL + "/scan-results", headers=SCAN, json=body)
    assert accepted.status_code == 200 and accepted.json()["scan_status"] == "pending"
    assert (
        await client.post(INTERNAL + "/scan-results", headers=SCAN, json=body)
    ).json()["duplicate"]
    assert (await client.post(f"{PUBLIC}/{revision}/complete", headers=headers)).json()[
        "scan_status"
    ] == "clean"
    claim_id = uuid.uuid4()
    job = (await claim(client, tenant, claim_id)).json()
    assert job["revision_id"] == revision
    assert (await claim(client, tenant, claim_id)).json() == job
    assert (await claim(client, tenant)).json() is None
    result = {
        "claim_id": str(claim_id),
        "status": "detected",
        "reason": "runtime_validation_required",
        "format": "gguf",
        "architecture": "llama",
        "interfaces": ["completion"],
        "context_length": 4096,
        "files": [
            {
                "name": "weights.gguf",
                "sha256": "a" * 64,
                "size_bytes": 10,
                "version_id": "version-1",
                "etag": "etag-1",
            }
        ],
    }
    address = f"{INTERNAL}/{revision}/inspection-result?tenant_id={tenant}"
    bad = {**result, "files": [{**result["files"][0], "version_id": "version-2"}]}
    assert (await client.post(address, headers=INSPECTION, json=bad)).status_code == 409
    assert (
        await client.post(address, headers=INSPECTION, json=result)
    ).status_code == 200
    assert (
        await client.post(address, headers=INSPECTION, json=result)
    ).status_code == 200
    assert (await client.get(f"{PUBLIC}/{revision}", headers=headers)).json()[
        "inspection"
    ]["status"] == "detected"
    # A newer failed scan closes the gate and clears the report in SQL. A
    # subsequent trusted clean rescan must make the revision claimable again.
    assert (
        await client.post(
            INTERNAL + "/scan-results",
            headers=SCAN,
            json=event(tenant, revision, result="Error"),
        )
    ).json()["scan_status"] == "error"
    assert (await claim(client, tenant)).json() is None
    assert (
        await client.post(
            INTERNAL + "/scan-results", headers=SCAN, json=event(tenant, revision)
        )
    ).json()["scan_status"] == "clean"
    new_job = (await claim(client, tenant)).json()
    assert new_job is not None and new_job["claim_id"] != str(claim_id)
    result["claim_id"] = new_job["claim_id"]
    assert (
        await client.post(address, headers=INSPECTION, json=result)
    ).status_code == 200
    # Late malware evidence dominates the prior clean scan and revokes its claim.
    assert (
        await client.post(
            INTERNAL + "/scan-results",
            headers=SCAN,
            json=event(tenant, revision, result="Malicious"),
        )
    ).json()["scan_status"] == "blocked"
    assert (
        await client.post(address, headers=INSPECTION, json=result)
    ).status_code == 409
    public = (await client.get(f"{PUBLIC}/{revision}", headers=headers)).json()
    assert public["inspection"] is None and public["scan_status"] == "blocked"


async def test_stale_wrong_source_or_bad_hash_cannot_authorize_work(scanner_plane):
    client, _, _ = scanner_plane
    headers, tenant, revision = await setup(scanner_plane)
    wrong = event(tenant, revision)
    wrong["topic"] = TOPIC + "-untrusted"
    assert (
        await client.post(INTERNAL + "/scan-results", headers=SCAN, json=wrong)
    ).status_code == 403
    stale = await client.post(
        INTERNAL + "/scan-results",
        headers=SCAN,
        json=event(tenant, revision, etag="older"),
    )
    assert stale.json()["reason"] == "superseded_version"
    bad_hash = await client.post(
        INTERNAL + "/scan-results",
        headers=SCAN,
        json=event(tenant, revision, sha="b" * 64),
    )
    assert bad_hash.json()["scan_status"] == "error"
    assert (await claim(client, tenant)).json() is None
    assert (await client.get(f"{PUBLIC}/{revision}", headers=headers)).json()[
        "scan_status"
    ] == "error"


async def test_concurrent_claims_and_expired_report_are_recoverable(scanner_plane):
    client, maker, _ = scanner_plane
    _, tenant, revision = await setup(scanner_plane)
    await client.post(
        INTERNAL + "/scan-results", headers=SCAN, json=event(tenant, revision)
    )
    jobs = await asyncio.gather(*(claim(client, tenant) for _ in range(4)))
    assert sum(response.json() is not None for response in jobs) == 1
    old = next(response.json() for response in jobs if response.json())
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, uuid.UUID(revision))
        row.inspection_claim_until = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    new = (await claim(client, tenant)).json()
    assert new["claim_id"] != old["claim_id"]
    result = {
        "claim_id": old["claim_id"],
        "status": "failed",
        "reason": "hash_mismatch",
    }
    assert (
        await client.post(
            f"{INTERNAL}/{revision}/inspection-result?tenant_id={tenant}",
            headers=INSPECTION,
            json=result,
        )
    ).status_code == 409
    result["claim_id"] = new["claim_id"]
    assert (
        await client.post(
            f"{INTERNAL}/{revision}/inspection-result?tenant_id={tenant}",
            headers=INSPECTION,
            json=result,
        )
    ).status_code == 200


async def test_same_configured_secret_cannot_cross_worker_purposes(
    scanner_plane, monkeypatch
):
    client, _, _ = scanner_plane
    _, tenant, revision = await setup(scanner_plane)
    monkeypatch.setenv("HYPERMESH_MODEL_INSPECTION_TOKEN", "s" * 32)
    response = await client.post(
        INTERNAL + "/scan-results", headers=SCAN, json=event(tenant, revision)
    )
    assert response.status_code == 401
    response = await client.post(
        INTERNAL + "/inspection-jobs/claim",
        headers={"X-Model-Inspection-Token": "s" * 32},
        json={"tenant_id": str(tenant), "claim_id": str(uuid.uuid4())},
    )
    assert response.status_code == 401


async def test_failed_revision_stops_retrying_so_later_work_can_advance(scanner_plane):
    client, maker, storage = scanner_plane
    headers, tenant, revision = await setup(scanner_plane)
    await client.post(
        INTERNAL + "/scan-results", headers=SCAN, json=event(tenant, revision)
    )
    claimed = (await claim(client, tenant)).json()
    path = f"{INTERNAL}/{revision}/inspection-failure?tenant_id={tenant}"
    for attempt in range(3):
        body = {
            "claim_id": claimed["claim_id"],
            "attempt_id": str(uuid.uuid4()),
            "reason": "storage_unavailable",
        }
        result = await client.post(path, headers=INSPECTION, json=body)
        assert result.status_code == 200
        assert result.json()["status"] == ("failed" if attempt == 2 else "retry")
        assert (
            await client.post(path, headers=INSPECTION, json=body)
        ).json() == result.json()
    assert (await claim(client, tenant, uuid.UUID(claimed["claim_id"]))).json() is None
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, uuid.UUID(revision))
        assert len(row.inspection_failures) == 3
        assert row.inspection["reason"] == "inspection_retry_limit"
    later = await created(client, headers)
    storage.files[blob_path(tenant, uuid.UUID(later), 0)] = {
        "version_id": "version-1",
        "etag": "etag-1",
        "size_bytes": 10,
    }
    assert (
        await client.post(f"{PUBLIC}/{later}/complete", headers=headers)
    ).status_code == 200
    assert (
        await client.post(
            INTERNAL + "/scan-results", headers=SCAN, json=event(tenant, later)
        )
    ).status_code == 200
    assert (await claim(client, tenant)).json()["revision_id"] == later


async def test_evidence_overflow_is_terminal_and_cannot_leave_a_clean_gate(
    scanner_plane,
):
    client, maker, _ = scanner_plane
    headers, tenant, revision = await setup(scanner_plane)
    await client.post(
        INTERNAL + "/scan-results", headers=SCAN, json=event(tenant, revision)
    )
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, uuid.UUID(revision))
        row.scan_evidence = [*row.scan_evidence] * scan_routes.MAX_SCAN_EVIDENCE
        await session.commit()
    result = await client.post(
        INTERNAL + "/scan-results",
        headers=SCAN,
        json=event(tenant, revision, result="Malicious"),
    )
    assert result.status_code == 200
    assert (
        result.json()["scan_status"] == "limited" and result.json()["accepted"] is False
    )
    assert (await claim(client, tenant)).json() is None
    owner = await client.get(f"{PUBLIC}/{revision}", headers=headers)
    assert owner.status_code == 200
    assert owner.json()["scan_status"] == "limited"
    listed = await client.get(PUBLIC, headers=headers)
    assert listed.status_code == 200
    assert any(row["scan_status"] == "limited" for row in listed.json())
