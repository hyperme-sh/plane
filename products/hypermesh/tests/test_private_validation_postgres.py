"""Private lab scopes, durable retries, exact grants and separate human approval."""

import copy
import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from hypermesh_service.domain.models import JobResultBody
from hypermesh_service.models import (
    HypermeshCatalogEntry,
    HypermeshDevice,
    HypermeshDeviceHealth,
    HypermeshJob,
    HypermeshLease,
    HypermeshModelRevision,
    HypermeshModelValidation,
)
from hypermesh_service.private_models import database, delivery, validation
from hypermesh_service.private_models.admission_contracts import canonical_hash
from hypermesh_service.private_models.storage import blob_path
from sqlalchemy import select
from test_private_model_upload_postgres import BASE, account, created
from test_private_model_upload_postgres import plane as plane  # noqa: PLC0414

pytestmark = pytest.mark.integration


class Authority:
    def __init__(self):
        self.rows = {}
        self.fail = False
        self.reject = False

    async def post(self, path, json):
        if self.reject:
            return httpx.Response(422, json={"detail": "License not supported"})
        if self.fail:
            raise httpx.ConnectError("test outage")
        if path == "":
            identity = json["admission_id"]
            value = {
                **json,
                "target_sha256": canonical_hash(json["target"]),
                "status": "sandboxing",
                "evidence": None,
            }
            if identity in self.rows:
                assert all(self.rows[identity][key] == json[key] for key in json)
            else:
                self.rows[identity] = value
            return httpx.Response(200, json=self.rows[identity])
        row = self.rows[path.split("/")[0]]
        if row["evidence"] is not None:
            assert row["evidence"] == json
        row["evidence"] = json
        row["status"] = (
            "hold"
            if json["soak_passed"]
            and json["egress_ok"] is True
            and json["egress_reason"]
            else "failed"
        )
        return httpx.Response(200, json=row)

    async def get(self, path):
        if path not in self.rows:
            return httpx.Response(404, json={"detail": "Admission not found"})
        return httpx.Response(200, json=self.rows[path])


@pytest.fixture
async def async_engine(db_async_url):
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(
        db_async_url, pool_size=1, max_overflow=0, pool_timeout=0.2
    )
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def lab(plane, monkeypatch):
    client, maker, storage = plane
    from hypermesh_service import middleware

    monkeypatch.setattr(middleware, "get_session_maker", lambda: maker)
    client._transport.app.add_middleware(middleware.HypermeshServiceDbMiddleware)
    monkeypatch.setattr(database, "get_session_maker", lambda: maker)
    monkeypatch.setenv("HYPERMESH_MODEL_LAB_ENABLED", "1")
    monkeypatch.setenv("HYPERMESH_RUNTIME_IMAGE_REPOSITORIES", '["ghcr.io/fyberlabs/test"]')
    profile = {
        "id": "llama-agx",
        "class_id": "agx-large",
        "image_ref": "ghcr.io/fyberlabs/test:test",
        "architectures": ["llama"],
        "configuration": {
            "context_tokens": 4096,
            "jinja": False,
            "timeout_seconds": 120,
        },
    }
    monkeypatch.setenv("HYPERMESH_MODEL_RUNTIME_PROFILES", json.dumps([profile]))
    client._transport.app.include_router(validation.router, prefix="/api/v1")
    client._transport.app.include_router(delivery.router, prefix="/api/v1")
    authority = Authority()

    @asynccontextmanager
    async def remote(tenant):
        try:
            yield authority
        except httpx.HTTPError:
            raise HTTPException(503, "Authority unavailable") from None

    monkeypatch.setattr(validation, "admission_client", remote)
    monkeypatch.setattr(delivery, "delivery_storage", remote)
    monkeypatch.setattr(
        delivery,
        "signed_url",
        AsyncMock(
            return_value="https://modeltest.blob.core.windows.net/quarantine/frozen?sig=transient"
        ),
    )
    headers, tenant, _subject, member = await account(maker)
    revision = uuid.UUID(await created(client, headers))
    path = blob_path(tenant, revision, 0)
    storage.files[path] = {"version_id": "v1", "etag": "e1", "size_bytes": 10}
    assert (
        await client.post(f"{BASE}/{revision}/complete", headers=headers)
    ).status_code == 200
    device_id = uuid.uuid4()
    monkeypatch.setenv(
        "HYPERMESH_MODEL_TRUSTED_LABS", json.dumps({str(tenant): [str(device_id)]})
    )
    now = datetime.now(UTC)
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        row.scan_state = "clean"
        row.scan_evidence = [
            {
                "event_id": str(uuid.uuid4()),
                "blob_path": path,
                "etag": "e1",
                "result": "No threats found",
                "sha256": "a" * 64,
                "finished_at": now.isoformat(),
            }
        ]
        row.inspection = {
            "claim_id": str(uuid.uuid4()),
            "files": [
                {
                    "name": "weights.gguf",
                    "size_bytes": 10,
                    "sha256": "a" * 64,
                    "version_id": "v1",
                    "etag": "e1",
                }
            ],
            "status": "detected",
            "reason": "runtime_validation_required",
            "format": "gguf",
            "architecture": "llama",
            "context_length": 8192,
        }
        session.add(
            HypermeshDevice(
                id=device_id,
                tenant_id=tenant,
                class_id="agx-large",
                host_org_id=uuid.uuid4(),
                serial=str(device_id),
                path_a={"intake_result": "accepted", "sku": "test", "vendor": "test", "module": "test", "identity": "test"},
                path_b_state="green",
                loaded_instance_state="none",
                lab=True,
                enrolled=True,
                host_type="model",
                last_heartbeat_at=now,
                created_at=now,
            )
        )
        await session.flush()
        session.add(
            HypermeshDeviceHealth(
                device_id=device_id,
                tenant_id=tenant,
                received_at=now,
                disk_free_bytes=100000000000,
            )
        )
        await session.commit()
    from hypermesh_service.interfaces.api import routes as api

    device = SimpleNamespace(id=device_id, tenant_id=tenant, class_id="agx-large")
    monkeypatch.setattr(api, "_require_device_auth", AsyncMock(return_value=device))
    monkeypatch.setattr(api, "_store", lambda request: None)
    yield client, maker, headers, tenant, revision, device, authority, member


async def planned(lab):
    client, _, headers, _, revision, _, _, _ = lab
    body = {"request_id": str(uuid.uuid4()), "profile_id": "llama-agx"}
    path = f"{BASE}/{revision}/validations"
    result = await client.post(path, headers=headers, json=body)
    assert result.status_code == 200, result.text
    retry = await client.post(path, headers=headers, json=body)
    assert retry.json() == result.json()
    return result.json(), path, body


async def test_lab_grant_and_hold_never_publish_or_certify(lab):
    client, maker, headers, tenant, revision, device, remote, _ = lab
    row, _, _ = await planned(lab)
    job = await validation.next_lab_job(device)
    assert (
        str(job.job_id) == row["lab_job_id"] and job.source_ref == f"hmblob:{revision}"
    )
    assert job.model_configuration["context_tokens"] == 4096
    path = f"/api/v1/hypermesh/agent/jobs/{job.job_id}/model-grant"
    grant = await client.post(
        path, headers=headers, json={"revision_id": str(revision)}
    )
    assert grant.status_code == 200, grant.text
    assert (
        grant.json()["version_id"] == "v1"
        and grant.headers["cache-control"] == "no-store"
    )
    request = SimpleNamespace(
        headers=headers, app=client._transport.app, state=SimpleNamespace()
    )
    body = JobResultBody(
        passed=True,
        image_hash="sha256:" + "a" * 64,
        device_id=device.id,
        egress_ok=True,
        egress_reason="no_egress_observed",
    )
    assert (await validation.lab_result(request, job.job_id, body)).status == "passed"
    assert remote.rows[row["validation_id"]]["status"] == "hold"
    # A retry after expiry recovers committed evidence without reopening work.
    from datetime import timedelta
    async with maker() as session:
        local = await session.get(HypermeshModelValidation, row["validation_id"])
        local.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    history = await client.get(f"{BASE}/{row['revision_id']}/validations", headers=headers)
    assert history.status_code == 200 and history.json()[0]["state"] == "reported"
    assert (await validation.lab_result(request, job.job_id, body)).status == "passed"
    assert await validation.next_lab_job(device) is None
    assert (
        await client.post(path, headers=headers, json={"revision_id": str(revision)})
    ).status_code == 409
    async with maker() as session:
        assert not list(
            await session.scalars(
                select(HypermeshCatalogEntry).where(
                    HypermeshCatalogEntry.tenant_id == tenant
                )
            )
        )
        actual = await session.get(HypermeshDevice, device.id)
        assert actual.path_b_state == "green" and actual.last_image_hash is None
        saved = await session.get(
            HypermeshModelValidation, uuid.UUID(row["validation_id"])
        )
        assert "sig=" not in str(saved.target) + str(saved.evidence)


async def test_outage_recovers_same_durable_assignment(lab):
    client, maker, headers, tenant, revision, device, remote, _ = lab
    remote.fail = True
    body = {"request_id": str(uuid.uuid4()), "profile_id": "llama-agx"}
    path = f"{BASE}/{revision}/validations"
    assert (await client.post(path, headers=headers, json=body)).status_code == 503
    async with maker() as session:
        rows = list(
            await session.scalars(
                select(HypermeshModelValidation).where(
                    HypermeshModelValidation.tenant_id == tenant
                )
            )
        )
        assert len(rows) == 1
        original = rows[0].lab_job_id
    remote.fail = False
    retry = await client.post(path, headers=headers, json=body)
    assert retry.status_code == 200 and retry.json()["lab_job_id"] == str(original)
    assert (await validation.next_lab_job(device)).job_id == original


async def test_wrong_host_late_malware_changed_profile_and_role_loss_deny(
    lab, monkeypatch
):
    client, maker, headers, tenant, revision, device, _, member = lab
    row, _, _ = await planned(lab)
    path = f"/api/v1/hypermesh/agent/jobs/{row['lab_job_id']}/model-grant"
    from hypermesh_service.interfaces.api import routes as api

    monkeypatch.setattr(
        api,
        "_require_device_auth",
        AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4(), tenant_id=tenant)),
    )
    assert (
        await client.post(path, headers=headers, json={"revision_id": str(revision)})
    ).status_code == 404
    monkeypatch.setattr(api, "_require_device_auth", AsyncMock(return_value=device))
    async with maker() as session:
        saved = await session.get(HypermeshModelRevision, revision)
        old = copy.deepcopy(saved.scan_evidence)
        saved.scan_evidence = [{**old[0], "result": "Malicious"}]
        await session.commit()
    assert (
        await client.post(path, headers=headers, json={"revision_id": str(revision)})
    ).status_code == 409
    async with maker() as session:
        saved = await session.get(HypermeshModelRevision, revision)
        saved.scan_evidence = old
        await session.commit()
    monkeypatch.setenv("HYPERMESH_MODEL_RUNTIME_PROFILES", "[]")
    assert (
        await client.post(path, headers=headers, json={"revision_id": str(revision)})
    ).status_code == 409
    from controlplane_db.models import UserGroupMembership
    from sqlalchemy import delete

    async with maker() as session:
        await session.execute(
            delete(UserGroupMembership).where(UserGroupMembership.user_id == member)
        )
        await session.commit()
    assert (
        await client.get(f"{BASE}/{revision}/validations", headers=headers)
    ).status_code == 403


async def test_missing_egress_or_failed_load_cannot_reach_human_allow(lab):
    client, _, headers, _, _, device, remote, _ = lab
    row, _, _ = await planned(lab)
    request = SimpleNamespace(
        headers=headers, app=client._transport.app, state=SimpleNamespace()
    )
    result = await validation.lab_result(
        request,
        uuid.UUID(row["lab_job_id"]),
        JobResultBody(passed=False, device_id=device.id),
    )
    assert result.status == "failed"
    assert remote.rows[row["validation_id"]]["status"] == "failed"


async def test_expired_assignment_denies_renewal_and_releases_dispatch(lab):
    from datetime import timedelta

    client, maker, headers, _, revision, device, _, _ = lab
    row, _, _ = await planned(lab)
    async with maker() as session:
        saved = await session.get(
            HypermeshModelValidation, uuid.UUID(row["validation_id"])
        )
        saved.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    assert await validation.next_lab_job(device) is None
    grant = await client.post(
        f"/api/v1/hypermesh/agent/jobs/{row['lab_job_id']}/model-grant",
        headers=headers,
        json={"revision_id": str(revision)},
    )
    assert grant.status_code == 409


async def test_permanent_authority_rejection_releases_the_committed_lab_assignment(lab):
    client, maker, headers, tenant, revision, device, remote, _ = lab
    remote.reject = True
    body = {"request_id": str(uuid.uuid4()), "profile_id": "llama-agx"}
    path = f"{BASE}/{revision}/validations"
    assert (await client.post(path, headers=headers, json=body)).status_code == 409
    async with maker() as session:
        row = await session.scalar(
            select(HypermeshModelValidation).where(
                HypermeshModelValidation.tenant_id == tenant
            )
        )
        assert (
            row.state == "expired"
            and row.evidence["reason"] == "admission_authority_rejected"
        )
    assert await validation.next_lab_job(device) is None
    assert (await client.post(path, headers=headers, json=body)).json()[
        "state"
    ] == "expired"
    history = await client.get(path, headers=headers)
    assert (
        history.status_code == 200
        and history.json()[0]["admission"]["status"] == "rejected"
    )
    remote.reject = False
    result = await client.post(
        path, headers=headers, json={**body, "request_id": str(uuid.uuid4())}
    )
    assert result.status_code == 200 and result.json()["lab_device_id"] == str(
        device.id
    )


async def test_self_reported_lab_flag_never_grants_private_delivery_trust(
    lab, monkeypatch
):
    client, _maker, headers, _tenant, revision, _device, remote, _member = lab
    monkeypatch.delenv("HYPERMESH_MODEL_TRUSTED_LABS", raising=False)
    response = await client.post(
        f"{BASE}/{revision}/validations",
        headers=headers,
        json={"request_id": str(uuid.uuid4()), "profile_id": "llama-agx"},
    )
    assert response.status_code == 409
    assert not remote.rows


async def test_removing_operator_lab_trust_revokes_dispatch_and_delivery(
    lab, monkeypatch
):
    _, _, _, _tenant, _, device, _, _ = lab
    await planned(lab)
    monkeypatch.setenv("HYPERMESH_MODEL_TRUSTED_LABS", "{}")
    assert await validation.next_lab_job(device) is None


async def test_unrecorded_request_ids_reject_duplicate_lab_reservations(lab):
    client, _, headers, _, revision, _, remote, _ = lab
    await planned(lab)
    again = await client.post(
        f"{BASE}/{revision}/validations",
        headers=headers,
        json={"request_id": str(uuid.uuid4()), "profile_id": "llama-agx"},
    )
    assert again.status_code == 409
    assert "active validation" in again.json()["detail"]
    assert len(remote.rows) == 1


def test_overdue_assignment_is_rendered_expired():
    from datetime import timedelta

    row = SimpleNamespace(
        id=uuid.uuid4(),
        revision_id=uuid.uuid4(),
        profile_id="llama-agx",
        target={},
        target_sha256="a" * 64,
        lab_job_id=uuid.uuid4(),
        lab_device_id=uuid.uuid4(),
        state="planned",
        created_at=datetime.now(UTC),
        expires_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    assert validation.view(row)["state"] == "expired"


@pytest.mark.parametrize("reason", ["Has Spaces", "uppercase", "no-egress"])
def test_invalid_egress_reason_is_rejected_at_request_boundary(reason):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        JobResultBody(
            passed=True, egress_reason=reason if reason != "uppercase" else "UPPERCASE"
        )


async def test_expired_request_retry_does_not_register_remote_authority(lab):
    from datetime import timedelta

    client, maker, headers, _, _, _, remote, _ = lab
    row, path, body = await planned(lab)
    async with maker() as session:
        saved = await session.get(
            HypermeshModelValidation, uuid.UUID(row["validation_id"])
        )
        saved.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    remote.fail = True
    result = await client.post(path, headers=headers, json=body)
    assert result.status_code == 200
    assert result.json()["state"] == "expired"


async def test_lost_remote_evidence_ack_survives_host_poll_and_result_retry(
    lab, monkeypatch
):
    client, maker, headers, _tenant, _, device, remote, _ = lab
    row, _, _ = await planned(lab)
    job = await validation.next_lab_job(device)
    request = SimpleNamespace(
        headers=headers, app=client._transport.app, state=SimpleNamespace()
    )
    body = JobResultBody(
        passed=True,
        image_hash="sha256:" + "a" * 64,
        device_id=device.id,
        egress_ok=True,
        egress_reason="no_egress_observed",
    )
    original = remote.post
    lost = False

    async def post(path, json):
        nonlocal lost
        response = await original(path, json)
        if path.endswith("/sandbox") and not lost:
            lost = True
            raise httpx.ConnectError("response lost after commit")
        return response

    monkeypatch.setattr(remote, "post", post)
    with pytest.raises(HTTPException):
        await validation.lab_result(request, job.job_id, body)
    assert remote.rows[str(row["validation_id"])]["status"] == "hold"
    assert await validation.next_lab_job(device) is None
    async with maker() as session:
        local = await session.get(HypermeshModelValidation, row["validation_id"])
        assert local.state == "planned" and local.evidence is None
    # A retry after expiry recovers committed evidence without reopening work.
    from datetime import timedelta
    async with maker() as session:
        local = await session.get(HypermeshModelValidation, row["validation_id"])
        local.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    history = await client.get(f"{BASE}/{row['revision_id']}/validations", headers=headers)
    assert history.status_code == 200 and history.json()[0]["state"] == "expired"
    assert history.json()[0]["recovery_pending"] is True
    assert (await validation.lab_result(request, job.job_id, body)).status == "passed"
    async with maker() as session:
        local = await session.get(HypermeshModelValidation, row["validation_id"])
        assert local.state == "reported" and local.evidence is not None


async def test_refunded_lease_does_not_block_trusted_lab(lab):
    from hypermesh_service.models import HypermeshLease

    _, maker, _, tenant, _, device, _, _ = lab
    async with maker() as session:
        session.add(
            HypermeshLease(
                id=uuid.uuid4(),
                tenant_id=tenant,
                device_id=device.id,
                kind="p1_hardware",
                renter_user_id=uuid.uuid4(),
                class_id=device.class_id,
                reserved_hours=1,
                status="refunded",
                ended_at=datetime.now(UTC),
                created_at=datetime.now(UTC),
            )
        )
        await session.commit()
    row, _, _ = await planned(lab)
    assert row["state"] == "planned"


async def test_history_releases_database_connection_before_remote_calls(lab, monkeypatch):
    client, maker, headers, _tenant, revision, _device, remote, _member = lab
    await planned(lab)
    original = remote.get
    async def get(path):
        # Fixture has a one-connection pool. This must finish while history is
        # waiting for the authority, rather than deadlock behind the request.
        async with maker() as session:
            assert await session.get(HypermeshModelRevision, revision) is not None
        return await original(path)
    monkeypatch.setattr(remote, "get", get)
    result = await client.get(f"{BASE}/{revision}/validations", headers=headers)
    assert result.status_code == 200


async def test_conflicting_inspected_license_never_creates_admission(lab):
    client, maker, headers, _tenant, revision, _device, remote, _ = lab
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        row.inspection = {**row.inspection, "license_metadata": "GPL-3.0"}
        await session.commit()
    result = await client.post(f"{BASE}/{revision}/validations", headers=headers,
        json={"request_id": str(uuid.uuid4()), "profile_id": "llama-agx"})
    assert result.status_code == 409 and "license" in result.json()["detail"]
    assert not remote.rows


async def test_assignment_retry_poll_and_grant_release_pool_during_remote_io(lab, monkeypatch):
    client, maker, headers, _tenant, revision, device, remote, _ = lab
    row, path, body = await planned(lab)
    async def connection_available():
        # A single shared connection must remain usable during every hop.
        async with maker() as session:
            assert await session.get(HypermeshModelRevision, revision) is not None
    original_post, original_get = remote.post, remote.get
    async def post(path, json):
        await connection_available()
        return await original_post(path, json)
    async def get(path):
        await connection_available()
        return await original_get(path)
    async def sign(*args):
        await connection_available()
        return "https://modeltest.blob.core.windows.net/quarantine/frozen?sig=transient"
    monkeypatch.setattr(remote, "post", post)
    monkeypatch.setattr(remote, "get", get)
    monkeypatch.setattr(delivery, "signed_url", sign)
    assert (await client.post(path, headers=headers, json=body)).status_code == 200
    assert (await validation.next_lab_job(device)).job_id == uuid.UUID(row["lab_job_id"])
    grant = await client.post(f"/api/v1/hypermesh/agent/jobs/{row['lab_job_id']}/model-grant",
        headers=headers, json={"revision_id": str(revision)})
    assert grant.status_code == 200, grant.text


async def test_grant_rechecks_owner_permission_after_sas_creation(lab, monkeypatch):
    from controlplane_db.models import User

    client, maker, headers, _tenant, revision, _device, _remote, member = lab
    row, _, _ = await planned(lab)
    async def revoke_during_sign(*args):
        async with maker() as session:
            owner = await session.get(User, member)
            owner.is_active = False
            await session.commit()
        return "https://modeltest.blob.core.windows.net/quarantine/frozen?sig=transient"
    monkeypatch.setattr(delivery, "signed_url", revoke_during_sign)
    grant = await client.post(f"/api/v1/hypermesh/agent/jobs/{row['lab_job_id']}/model-grant",
        headers=headers, json={"revision_id": str(revision)})
    assert grant.status_code == 403 and "download_url" not in grant.json()


async def test_result_releases_pool_for_both_authority_hops_and_rechecks_owner(lab, monkeypatch):
    from controlplane_db.models import User

    client, maker, headers, _tenant, revision, device, remote, member = lab
    row, _, _ = await planned(lab)
    original_get, original_post = remote.get, remote.post
    async def get(path):
        async with maker() as session:
            assert await session.get(HypermeshModelRevision, revision) is not None
        return await original_get(path)
    async def post(path, json):
        response = await original_post(path, json)
        if path.endswith("/sandbox"):
            async with maker() as session:
                user = await session.get(User, member)
                user.is_active = False
                await session.commit()
        return response
    monkeypatch.setattr(remote, "get", get)
    monkeypatch.setattr(remote, "post", post)
    request = SimpleNamespace(headers=headers, app=client._transport.app, state=SimpleNamespace())
    body = JobResultBody(passed=True, image_hash="sha256:" + "a" * 64,
        device_id=device.id, egress_ok=True, egress_reason="no_egress_observed")
    with pytest.raises(HTTPException) as denied:
        await validation.lab_result(request, uuid.UUID(row["lab_job_id"]), body)
    assert denied.value.status_code == 403
    async with maker() as session:
        saved = await session.get(HypermeshModelValidation, uuid.UUID(row["validation_id"]))
        assert saved.state == "planned" and saved.evidence is None
        user = await session.get(User, member)
        user.is_active = True
        await session.commit()
    # The exact acknowledged evidence remains recoverable after the transient
    # local permission denial, without posting it again or holding SQL remotely.
    assert (await validation.lab_result(request, uuid.UUID(row["lab_job_id"]), body)).status == "passed"


async def test_result_ack_cannot_revive_an_assignment_revoked_during_remote_post(lab, monkeypatch):
    client, maker, headers, _tenant, _revision, device, remote, _ = lab
    row, _, _ = await planned(lab)
    original = remote.post
    async def revoke(path, json):
        response = await original(path, json)
        if path.endswith("/sandbox"):
            async with maker() as session:
                current = await session.get(HypermeshModelValidation, uuid.UUID(row["validation_id"]))
                current.state = "revoked"
                await session.commit()
        return response
    monkeypatch.setattr(remote, "post", revoke)
    request = SimpleNamespace(headers=headers, app=client._transport.app, state=SimpleNamespace())
    body = JobResultBody(passed=True, image_hash="sha256:" + "a" * 64,
        device_id=device.id, egress_ok=True, egress_reason="no_egress_observed")
    for _ in range(2):
        with pytest.raises(HTTPException) as denied:
            await validation.lab_result(request, uuid.UUID(row["lab_job_id"]), body)
        assert denied.value.status_code == 409
    async with maker() as session:
        current = await session.get(HypermeshModelValidation, uuid.UUID(row["validation_id"]))
        assert current.state == "revoked" and current.evidence is None
    history = await client.get(f"{BASE}/{row['revision_id']}/validations", headers=headers)
    assert history.status_code == 200
    assert history.json()[0]["state"] == "revoked"


async def test_grant_rechecks_authority_after_sas_creation(lab, monkeypatch):
    client, _, headers, _, revision, _, remote, _ = lab
    row, _, _ = await planned(lab)
    async def deny_during_sign(*args):
        remote.rows[row["validation_id"]]["status"] = "denied"
        return "https://modeltest.blob.core.windows.net/quarantine/frozen?sig=transient"
    monkeypatch.setattr(delivery, "signed_url", deny_during_sign)
    result = await client.post(f"/api/v1/hypermesh/agent/jobs/{row['lab_job_id']}/model-grant",
        headers=headers, json={"revision_id": str(revision)})
    assert result.status_code == 409 and "download_url" not in result.json()


@pytest.mark.parametrize("poll_before_retry", [False, True])
async def test_removed_lab_trust_cannot_recover_lost_authority_ack(
    lab, monkeypatch, poll_before_retry
):
    client, maker, headers, _tenant, _, device, remote, _ = lab
    row, _, _ = await planned(lab)
    job = await validation.next_lab_job(device)
    request = SimpleNamespace(
        headers=headers, app=client._transport.app, state=SimpleNamespace()
    )
    body = JobResultBody(
        passed=True,
        image_hash="sha256:" + "a" * 64,
        device_id=device.id,
        egress_ok=True,
        egress_reason="no_egress_observed",
    )
    original = remote.post
    lost = False

    async def post(path, json):
        nonlocal lost
        response = await original(path, json)
        if path.endswith("/sandbox") and not lost:
            lost = True
            raise httpx.ConnectError("response lost after commit")
        return response

    monkeypatch.setattr(remote, "post", post)
    with pytest.raises(HTTPException):
        await validation.lab_result(request, job.job_id, body)
    assert remote.rows[str(row["validation_id"])]["status"] == "hold"
    monkeypatch.setenv("HYPERMESH_MODEL_TRUSTED_LABS", "{}")
    if poll_before_retry:
        assert await validation.next_lab_job(device) is None
    else:
        with pytest.raises(HTTPException) as denied:
            await validation.lab_result(request, job.job_id, body)
        assert denied.value.status_code == 409
    async with maker() as session:
        local = await session.get(HypermeshModelValidation, row["validation_id"])
        assert local.state == "revoked" and local.evidence is None
    history = await client.get(f"{BASE}/{row['revision_id']}/validations", headers=headers)
    assert history.status_code == 200 and history.json()[0]["state"] == "revoked"
    with pytest.raises(HTTPException) as denied:
        await validation.lab_result(request, job.job_id, body)
    assert denied.value.status_code == 409


@pytest.mark.parametrize("field,value", [("enrolled", False), ("path_b_state", "suspended"), ("archived_at", datetime.now(UTC))])
async def test_result_rechecks_host_posture_after_remote_post(lab, monkeypatch, field, value):
    client, maker, headers, _tenant, _revision, device, remote, _member = lab
    row, _, _ = await planned(lab)
    original = remote.post
    async def change_posture(path, json):
        result = await original(path, json)
        async with maker() as session:
            host = await session.get(HypermeshDevice, device.id)
            setattr(host, field, value)
            await session.commit()
        return result
    monkeypatch.setattr(remote, "post", change_posture)
    with pytest.raises(HTTPException) as error:
        await validation.lab_result(SimpleNamespace(headers=headers, app=client._transport.app, state=SimpleNamespace()), uuid.UUID(row["lab_job_id"]), JobResultBody(passed=True, image_hash="a" * 64, egress_ok=True, egress_reason="test"))
    assert error.value.status_code == 409
    async with maker() as session:
        local = await session.get(HypermeshModelValidation, uuid.UUID(row["validation_id"]))
        assert local.state == "revoked" and local.evidence is None


async def test_history_does_not_expose_auditor_subject(lab):
    client, _maker, headers, _tenant, revision, _device, remote, _member = lab
    row, _, _ = await planned(lab)
    remote.rows[row["validation_id"]]["audit"] = [{"resolved_by": "private-human-subject"}]
    result = await client.get(f"{BASE}/{revision}/validations", headers=headers)
    assert result.status_code == 200
    assert "private-human-subject" not in result.text
    assert "audit" not in result.json()[0]["admission"]


async def test_grant_refreshes_host_after_signing(lab, monkeypatch):
    client, maker, headers, _tenant, revision, device, _remote, _member = lab
    row, _, _ = await planned(lab)
    async def signing(*args):
        async with maker() as session:
            host = await session.get(HypermeshDevice, device.id)
            host.enrolled = False
            await session.commit()
        return "https://modeltest.blob.core.windows.net/quarantine/frozen?sig=test"
    monkeypatch.setattr(delivery, "signed_url", signing)
    result = await client.post(f"/api/v1/hypermesh/agent/jobs/{row['lab_job_id']}/model-grant", headers=headers, json={"revision_id": str(revision)})
    assert result.status_code == 409 and "download_url" not in result.json()


async def test_public_lab_scheduler_preserves_private_reservation(lab, migrated_postgres):
    from datetime import timedelta
    from hypermesh_service.host_certification import ready_lab_devices
    from hypermesh_service.lab_queue import queue_lab_soak_for_class
    from hypermesh_service.persist import SqlPersistSession, _device_from_row
    from hypermesh_service.store import HypermeshStore

    _client, maker, _headers, tenant, _revision, device, _remote, _member = lab
    row, _, _ = await planned(lab)
    async with maker() as session:
        host = await session.get(HypermeshDevice, device.id)
        host.path_a = {"intake_result": "accepted", "sku": "test", "vendor": "test", "module": "test", "identity": "test"}
        await session.commit()
        payload = {c.key: getattr(host, c.key) for c in host.__table__.columns}
    persist = SqlPersistSession.from_url(migrated_postgres)
    try:
        store = HypermeshStore()
        store._persist = persist
        store.devices.setdefault(tenant, {})[device.id] = _device_from_row(payload)
        assert ready_lab_devices(store, tenant, device.class_id) == []
        with pytest.raises(HTTPException) as error:
            await queue_lab_soak_for_class(store, tenant_id=tenant, class_id=device.class_id, catalog_id="public-lab-test")
        assert error.value.status_code == 409
        async with maker() as session:
            current = await session.get(HypermeshModelValidation, uuid.UUID(row["validation_id"]))
            assert current.state == "planned"
            current.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()
        assert [host.id for host in ready_lab_devices(store, tenant, device.class_id)] == [device.id]
    finally:
        persist._engine.dispose()


@pytest.mark.parametrize("rejection", [401, 403, 410])
async def test_result_rechecks_host_credential_after_remote_post(lab, rejection):
    from hypermesh_service.interfaces.api import routes as api

    client, maker, headers, _tenant, _revision, device, _remote, _member = lab
    row, _, _ = await planned(lab)
    api._require_device_auth.side_effect = [device, HTTPException(rejection, "Invalid device credential")]
    with pytest.raises(HTTPException) as error:
        await validation.lab_result(SimpleNamespace(headers=headers, app=client._transport.app, state=SimpleNamespace()), uuid.UUID(row["lab_job_id"]), JobResultBody(passed=True, image_hash="a" * 64, egress_ok=True, egress_reason="test"))
    assert error.value.status_code == rejection
    async with maker() as session:
        local = await session.get(HypermeshModelValidation, uuid.UUID(row["validation_id"]))
        assert local.state == "revoked" and local.evidence is None


async def test_result_rechecks_competing_host_work_after_remote_post(lab, monkeypatch):
    client, maker, headers, tenant, _revision, device, remote, _member = lab
    row, _, _ = await planned(lab)
    original = remote.post

    async def queue_other_job(path, json):
        result = await original(path, json)
        async with maker() as session:
            session.add(HypermeshJob(id=uuid.uuid4(), tenant_id=tenant, device_id=device.id, kind="path_b", status="pending", created_at=datetime.now(UTC)))
            await session.commit()
        return result

    monkeypatch.setattr(remote, "post", queue_other_job)
    with pytest.raises(HTTPException) as error:
        await validation.lab_result(SimpleNamespace(headers=headers, app=client._transport.app, state=SimpleNamespace()), uuid.UUID(row["lab_job_id"]), JobResultBody(passed=True, image_hash="a" * 64, egress_ok=True, egress_reason="test"))
    assert error.value.status_code == 409
    async with maker() as session:
        local = await session.get(HypermeshModelValidation, uuid.UUID(row["validation_id"]))
        assert local.state == "revoked" and local.evidence is None


async def test_history_without_remote_rows_needs_no_authority_configuration(lab, monkeypatch):
    client, _maker, headers, _tenant, revision, _device, _remote, _member = lab

    @asynccontextmanager
    async def unconfigured(tenant):
        raise HTTPException(503, "Private admission authority is not configured")
        yield

    monkeypatch.setattr(validation, "admission_client", unconfigured)
    result = await client.get(f"{BASE}/{revision}/validations", headers=headers)
    assert result.status_code == 200 and result.json() == []


async def test_renter_lease_selection_skips_a_reserved_lab_host(lab, migrated_postgres):
    from datetime import timedelta

    from hypermesh_service.domain.models import LeaseCreate
    from hypermesh_service.leases import _placement_matches
    from hypermesh_service.persist import SqlPersistSession, _device_from_row
    from hypermesh_service.store import HypermeshStore

    _client, maker, _headers, tenant, _revision, device, _remote, _member = lab
    row, _, _ = await planned(lab)
    async with maker() as session:
        host = await session.get(HypermeshDevice, device.id)
        host.sell_state = "selling"
        host.loaded_instance_state = "green"
        host.path_a = {"intake_result": "accepted", "sku": "test", "vendor": "test", "module": "test", "identity": "test"}
        await session.commit()
        payload = {c.key: getattr(host, c.key) for c in host.__table__.columns}
    persist = SqlPersistSession.from_url(migrated_postgres)
    try:
        store = HypermeshStore()
        store._persist = persist
        store.devices.setdefault(tenant, {})[device.id] = _device_from_row(payload)
        by_device = LeaseCreate(request_id=uuid.uuid4(), kind="p1_hardware", class_id=device.class_id, device_id=device.id, purpose="renter")
        by_class = LeaseCreate(request_id=uuid.uuid4(), kind="p1_hardware", class_id=device.class_id, purpose="service")
        assert _placement_matches(store, tenant, by_device) == []
        assert _placement_matches(store, tenant, by_class) == []
        async with maker() as session:
            current = await session.get(HypermeshModelValidation, uuid.UUID(row["validation_id"]))
            current.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()
        # Once the reservation ends the same host is an ordinary candidate.
        assert [host.id for host in _placement_matches(store, tenant, by_class)] == [device.id]
    finally:
        persist._engine.dispose()


async def test_lease_row_is_not_written_for_a_host_reserved_after_selection(lab, migrated_postgres):
    from datetime import timedelta

    from hypermesh_service.domain.models import Lease, LeaseKind, LeaseStatus
    from hypermesh_service.persist import SqlPersistSession
    from hypermesh_service.store import HypermeshStore

    _client, maker, _headers, tenant, _revision, device, _remote, _member = lab
    row, _, _ = await planned(lab)

    def offered():
        return Lease(
            id=uuid.uuid4(), tenant_id=tenant, kind=LeaseKind.P1_HARDWARE,
            status=LeaseStatus.OFFERED, renter_user_id=uuid.uuid4(),
            class_id=device.class_id, device_id=device.id, reserved_hours=1,
            created_at=datetime.now(UTC), purpose="renter",
        )

    persist = SqlPersistSession.from_url(migrated_postgres)
    try:
        store = HypermeshStore()
        store._persist = persist
        blocked = offered()
        assert store.add_lease_unless_lab_reserved(blocked) is False
        assert blocked.id not in store.leases_for(tenant)
        async with maker() as session:
            assert await session.get(HypermeshLease, blocked.id) is None
            current = await session.get(HypermeshModelValidation, uuid.UUID(row["validation_id"]))
            current.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()
        allowed = offered()
        assert store.add_lease_unless_lab_reserved(allowed) is True
        async with maker() as session:
            assert await session.get(HypermeshLease, allowed.id) is not None
    finally:
        persist._engine.dispose()


async def test_history_of_an_outage_expired_assignment_needs_no_remote_record(lab):
    from datetime import timedelta

    client, maker, headers, _tenant, revision, _device, remote, _member = lab
    row, path, body = await planned(lab)
    async with maker() as session:
        saved = await session.get(HypermeshModelValidation, uuid.UUID(row["validation_id"]))
        saved.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    remote.fail = True
    assert (await client.post(path, headers=headers, json=body)).status_code == 200
    remote.fail = False
    # The authority never saw this assignment.
    remote.rows.pop(row["validation_id"], None)
    result = await client.get(f"{BASE}/{revision}/validations", headers=headers)
    assert result.status_code == 200, result.text
    item = result.json()[0]
    assert item["state"] == "expired"
    assert item["admission"] == {"status": "rejected", "reason": "lab_assignment_expired"}


async def test_unpaid_offered_lease_does_not_block_lab_validation(lab, migrated_postgres):
    from hypermesh_service.domain.models import Lease, LeaseKind, LeaseStatus
    from hypermesh_service.persist import SqlPersistSession
    from hypermesh_service.store import HypermeshStore

    _client, maker, _headers, tenant, _revision, device, _remote, _member = lab
    offered = Lease(
        id=uuid.uuid4(), tenant_id=tenant, kind=LeaseKind.P1_HARDWARE,
        status=LeaseStatus.OFFERED, renter_user_id=uuid.uuid4(),
        class_id=device.class_id, device_id=device.id, reserved_hours=1,
        created_at=datetime.now(UTC), purpose="renter", billing_record_id=uuid.uuid4(),
    )
    persist = SqlPersistSession.from_url(migrated_postgres)
    try:
        store = HypermeshStore()
        store._persist = persist
        assert store.add_lease_unless_lab_reserved(offered) is True
    finally:
        persist._engine.dispose()
    row, _, _ = await planned(lab)
    assert row["state"] == "planned"


async def _claim(lab, migrated_postgres, *, age_seconds=0):
    from datetime import timedelta

    from hypermesh_service.domain.models import Lease, LeaseKind, LeaseStatus
    from hypermesh_service.persist import SqlPersistSession
    from hypermesh_service.store import HypermeshStore

    _client, _maker, _headers, tenant, _revision, device, _remote, _member = lab
    claim = Lease(
        id=uuid.uuid4(), tenant_id=tenant, kind=LeaseKind.P1_HARDWARE,
        status=LeaseStatus.OFFERED, renter_user_id=uuid.uuid4(),
        class_id=device.class_id, device_id=device.id, reserved_hours=1,
        created_at=datetime.now(UTC) - timedelta(seconds=age_seconds), purpose="renter",
    )
    persist = SqlPersistSession.from_url(migrated_postgres)
    try:
        store = HypermeshStore()
        store._persist = persist
        return store.add_lease_unless_lab_reserved(claim)
    finally:
        persist._engine.dispose()


async def _validation_status(lab):
    client, _, headers, _, revision, _, _, _ = lab
    result = await client.post(
        f"{BASE}/{revision}/validations", headers=headers,
        json={"request_id": str(uuid.uuid4()), "profile_id": "llama-agx"},
    )
    return result.status_code


async def test_provisional_lease_claim_refuses_a_competing_lab_validation(lab, migrated_postgres):
    assert await _claim(lab, migrated_postgres) is True
    assert await _validation_status(lab) == 409


async def test_expired_provisional_claim_no_longer_holds_the_lab_host(lab, migrated_postgres):
    from hypermesh_service.leases import PROVISIONAL_CLAIM_SECONDS

    assert await _claim(lab, migrated_postgres, age_seconds=PROVISIONAL_CLAIM_SECONDS + 5) is True
    assert await _validation_status(lab) == 200


async def test_paid_transition_takes_the_device_lock_and_sees_a_reservation(lab, migrated_postgres):
    from datetime import timedelta

    from hypermesh_service.domain.models import Lease, LeaseKind, LeaseStatus
    from hypermesh_service.persist import SqlPersistSession
    from hypermesh_service.store import HypermeshStore

    _client, maker, _headers, tenant, _revision, device, _remote, _member = lab
    offered = Lease(
        id=uuid.uuid4(), tenant_id=tenant, kind=LeaseKind.P1_HARDWARE,
        status=LeaseStatus.OFFERED, renter_user_id=uuid.uuid4(),
        class_id=device.class_id, device_id=device.id, reserved_hours=1,
        created_at=datetime.now(UTC), purpose="renter", billing_record_id=uuid.uuid4(),
    )
    persist = SqlPersistSession.from_url(migrated_postgres)
    try:
        store = HypermeshStore()
        store._persist = persist
        assert store.add_lease_unless_lab_reserved(offered) is True
        row, _, _ = await planned(lab)
        assert store.claim_lease_transition(
            tenant, offered.id, expect_status=LeaseStatus.OFFERED, status=LeaseStatus.PAID, lab_free=True,
        ) is False
        async with maker() as session:
            assert (await session.get(HypermeshLease, offered.id)).status == "offered"
            current = await session.get(HypermeshModelValidation, uuid.UUID(row["validation_id"]))
            current.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()
        assert store.claim_lease_transition(
            tenant, offered.id, expect_status=LeaseStatus.OFFERED, status=LeaseStatus.PAID, lab_free=True,
        ) is True
    finally:
        persist._engine.dispose()


async def test_a_host_holds_only_one_fresh_provisional_claim(lab, migrated_postgres):
    from hypermesh_service.leases import PROVISIONAL_CLAIM_SECONDS

    assert await _claim(lab, migrated_postgres) is True
    # A second checkout cannot stack another claim on the same host.
    assert await _claim(lab, migrated_postgres) is False


async def test_a_lapsed_provisional_claim_does_not_block_a_new_one(lab, migrated_postgres):
    from hypermesh_service.leases import PROVISIONAL_CLAIM_SECONDS

    assert await _claim(lab, migrated_postgres, age_seconds=PROVISIONAL_CLAIM_SECONDS + 5) is True
    assert await _claim(lab, migrated_postgres) is True


async def test_history_of_a_locally_revoked_unregistered_assignment_needs_no_remote_record(lab):
    client, maker, headers, _tenant, revision, _device, remote, _member = lab
    row, _, _ = await planned(lab)
    async with maker() as session:
        saved = await session.get(HypermeshModelValidation, uuid.UUID(row["validation_id"]))
        saved.state = "revoked"
        await session.commit()
    remote.rows.pop(row["validation_id"], None)
    result = await client.get(f"{BASE}/{revision}/validations", headers=headers)
    assert result.status_code == 200, result.text
    item = result.json()[0]
    assert item["state"] == "revoked"
    assert item["admission"] == {"status": "rejected", "reason": "lab_assignment_revoked"}


async def test_renter_claim_limit_holds_across_concurrent_replicas(lab, migrated_postgres):
    import asyncio
    from datetime import timedelta

    from sqlalchemy import func, select

    from hypermesh_service.domain.models import Lease, LeaseKind, LeaseStatus
    from hypermesh_service.persist import PROVISIONAL_CLAIMS_PER_RENTER, SqlPersistSession
    from hypermesh_service.store import HypermeshStore

    _client, maker, _headers, tenant, _revision, device, _remote, _member = lab
    renter = uuid.uuid4()

    def attempt():
        # Each call is its own replica: separate engine, no shared memory.
        claim = Lease(
            id=uuid.uuid4(), tenant_id=tenant, kind=LeaseKind.P1_HARDWARE,
            status=LeaseStatus.OFFERED, renter_user_id=renter, class_id=device.class_id,
            reserved_hours=1, created_at=datetime.now(UTC), purpose="renter",
        )
        persist = SqlPersistSession.from_url(migrated_postgres)
        try:
            store = HypermeshStore()
            store._persist = persist
            return store.add_lease_unless_lab_reserved(claim)
        finally:
            persist._engine.dispose()

    results = await asyncio.gather(*(asyncio.to_thread(attempt) for _ in range(10)))
    assert sum(results) == PROVISIONAL_CLAIMS_PER_RENTER
    async with maker() as session:
        count = await session.scalar(select(func.count()).select_from(HypermeshLease).where(
            HypermeshLease.tenant_id == tenant, HypermeshLease.renter_user_id == renter))
        assert count == PROVISIONAL_CLAIMS_PER_RENTER


async def test_provisional_claim_renewal_keeps_host_reserved(lab, migrated_postgres):
    from datetime import timedelta
    from hypermesh_service.persist import SqlPersistSession
    from hypermesh_service.models import HypermeshLease
    from sqlalchemy import select
    assert await _claim(lab, migrated_postgres)
    _, maker, _, tenant, _, device, _, _ = lab
    async with maker() as session:
        claim = await session.scalar(select(HypermeshLease).where(HypermeshLease.tenant_id == tenant))
        previous = claim.created_at
        lease_id = claim.id
    persist = SqlPersistSession.from_url(migrated_postgres)
    try:
        assert persist.renew_provisional_claim(tenant, lease_id)
        assert not persist.renew_provisional_claim(uuid.uuid4(), lease_id)
        async with maker() as session:
            claim = await session.get(HypermeshLease, lease_id)
            assert claim.created_at >= previous
            claim.created_at = datetime.now(UTC) - timedelta(minutes=3)
            await session.commit()
        assert not persist.renew_provisional_claim(tenant, lease_id)
    finally:
        persist._engine.dispose()
    assert await _validation_status(lab) == 200


async def test_expired_request_claim_is_removed_once_without_touching_fresh_or_paid_claims(lab, migrated_postgres):
    from datetime import timedelta
    from concurrent.futures import ThreadPoolExecutor
    from sqlalchemy import select
    from hypermesh_service.persist import SqlPersistSession
    assert await _claim(lab, migrated_postgres)
    _, maker, _, tenant, _, _, _, _ = lab
    async with maker() as session:
        claim = await session.scalar(select(HypermeshLease).where(HypermeshLease.tenant_id == tenant))
        claim.offer_request_sha256 = "a" * 64
        identifier = claim.id
        await session.commit()
    persist = SqlPersistSession.from_url(migrated_postgres)
    try:
        assert not persist.expire_provisional_request_claim(tenant, identifier, "a" * 64)
        async with maker() as session:
            claim = await session.get(HypermeshLease, identifier)
            claim.created_at = datetime.now(UTC) - timedelta(minutes=3)
            claim.billing_record_id = uuid.uuid4()
            await session.commit()
        assert not persist.expire_provisional_request_claim(tenant, identifier, "a" * 64)
        async with maker() as session:
            claim = await session.get(HypermeshLease, identifier)
            claim.billing_record_id = None
            await session.commit()
        assert not persist.expire_provisional_request_claim(tenant, identifier, "b" * 64)
        assert not persist.expire_provisional_request_claim(uuid.uuid4(), identifier, "a" * 64)
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda _: persist.expire_provisional_request_claim(tenant, identifier, "a" * 64), range(2)))
        assert sum(results) == 1
    finally:
        persist._engine.dispose()


async def test_lost_creator_cannot_renew_delete_or_commit_replacement_claim(lab, migrated_postgres):
    from datetime import timedelta
    from sqlalchemy import select
    from hypermesh_service.persist import SqlPersistSession
    assert await _claim(lab, migrated_postgres)
    _, maker, _, tenant, _, device, _, _ = lab
    async with maker() as session:
        row = await session.scalar(select(HypermeshLease).where(HypermeshLease.tenant_id == tenant))
        identifier, original = row.id, row.created_at
        # The retry expired and replaced the original generation with this ID.
        replacement = original + timedelta(seconds=1)
        row.created_at = replacement
        await session.commit()
    persist = SqlPersistSession.from_url(migrated_postgres)
    try:
        assert not persist.renew_provisional_claim(tenant, identifier, original, datetime.now(UTC))
        assert not persist.release_provisional_claim(tenant, identifier, original)
        assert not persist.insert_lease_unless_lab_reserved(tenant, device.id, identifier,
            {"id": identifier, "tenant_id": tenant, "device_id": device.id,
             "status": "offered", "billing_record_id": uuid.uuid4()}, expected_created_at=original)
        async with maker() as session:
            row = await session.get(HypermeshLease, identifier)
            assert row.created_at == replacement and row.billing_record_id is None
            row.billing_record_id = uuid.uuid4()
            await session.commit()
        assert not persist.release_provisional_claim(tenant, identifier, replacement)
    finally:
        persist._engine.dispose()


async def test_failed_request_retains_versions_without_holding_lab_host(lab, migrated_postgres):
    from hypermesh_service.persist import SqlPersistSession
    assert await _claim(lab, migrated_postgres)
    _, maker, _, tenant, _, _, _, _ = lab
    async with maker() as session:
        row = await session.scalar(select(HypermeshLease).where(HypermeshLease.tenant_id == tenant))
        row.offer_request_sha256 = 'a' * 64
        row.ruleset_version = 'original-rule'
        row.throughput_map_version = 'catalog-throughput/v1:' + 'b' * 64
        identifier, generation = row.id, row.created_at
        await session.commit()
    persist = SqlPersistSession.from_url(migrated_postgres)
    try:
        assert not persist.release_provisional_claim(uuid.uuid4(), identifier, generation, retain_receipt=True)
        assert persist.release_provisional_claim(tenant, identifier, generation, retain_receipt=True)
        retained = persist.load_lease_row(tenant, identifier)
        assert retained['status'] == 'failed' and retained['billing_record_id'] is None
        assert retained['ruleset_version'] == 'original-rule'
        assert retained['throughput_map_version'] == 'catalog-throughput/v1:' + 'b' * 64
        assert await _validation_status(lab) == 200
        assert not persist.expire_provisional_request_claim(tenant, identifier, 'c' * 64)
        assert persist.expire_provisional_request_claim(tenant, identifier, 'a' * 64)
        assert persist.load_lease_row(tenant, identifier) is None
    finally:
        persist._engine.dispose()


async def test_recovery_replaces_one_generation_atomically_with_saved_versions(lab, migrated_postgres):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta
    from hypermesh_service.persist import SqlPersistSession
    assert await _claim(lab, migrated_postgres)
    _, maker, _, tenant, _, device, _, _ = lab
    async with maker() as session:
        row = await session.scalar(select(HypermeshLease).where(HypermeshLease.tenant_id == tenant))
        row.offer_request_sha256 = 'a' * 64
        row.ruleset_version = 'original-rule'
        row.throughput_map_version = 'original-map'
        identifier, generation = row.id, row.created_at
        await session.commit()
    persist = SqlPersistSession.from_url(migrated_postgres)
    try:
        assert persist.release_provisional_claim(tenant, identifier, generation, retain_receipt=True)
        payload = persist.load_lease_row(tenant, identifier) | {
            'status': 'offered', 'created_at': generation + timedelta(seconds=1),
            'ruleset_version': 'new-rule', 'throughput_map_version': 'new-map'}
        assert not persist.insert_lease_unless_lab_reserved(tenant, device.id, identifier,
            payload | {'offer_request_sha256': 'c' * 64}, recover_created_at=generation)
        with ThreadPoolExecutor(2) as workers:
            wins = list(workers.map(lambda _: persist.insert_lease_unless_lab_reserved(
                tenant, device.id, identifier, payload, recover_created_at=generation), range(2)))
        assert sum(wins) == 1
        stored = persist.load_lease_row(tenant, identifier)
        assert stored['created_at'] == payload['created_at']
        assert stored['ruleset_version'] == 'original-rule'
        assert stored['throughput_map_version'] == 'original-map'
    finally:
        persist._engine.dispose()
