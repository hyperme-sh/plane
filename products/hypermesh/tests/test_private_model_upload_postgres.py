"""Private upload HTTP behavior across durable independent transactions."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from controlplane_db.models import Group, Role, Tenant, User, UserGroupMembership
from controlplane_identity.security.tenant_session_jwt import mint_tenant_session_jwt
from fastapi import FastAPI, HTTPException
from hypermesh_service.models import HypermeshModelRevision
from hypermesh_service.private_models import routes
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker

pytestmark = pytest.mark.integration
BASE = "/api/v1/hypermesh/private-models"


class Storage:
    def __init__(self):
        self.files = {}
        self.grants = []

    async def upload_url(self, path, *, expires_at):
        self.grants.append((path, expires_at))
        return (
            f"https://modeltest.blob.core.windows.net/quarantine/{path}?sig=test-only"
        )

    async def properties(self, path):
        if path not in self.files:
            raise HTTPException(409, "Complete every declared file before sealing")
        return {"blob_path": path, **self.files[path]}


@pytest.fixture
async def plane(async_engine, monkeypatch):
    maker = async_sessionmaker(async_engine, expire_on_commit=False)
    monkeypatch.setattr(routes, "get_session_maker", lambda: maker)
    monkeypatch.setenv("HYPERMESH_MODEL_UPLOAD_BROKER_KEY", "b" * 32)
    monkeypatch.setenv(
        "HYPERMESH_MODEL_UPLOAD_BROKER_URL", "https://uploads.hyperme.sh"
    )
    monkeypatch.setenv("HYPERMESH_MODEL_UPLOADS_ENABLED", "1")
    monkeypatch.setenv("HYPERMESH_MODEL_STORAGE_ACCOUNT", "modeltest")
    monkeypatch.setenv("HYPERMESH_MODEL_QUARANTINE_CONTAINER", "quarantine")
    storage = Storage()

    @asynccontextmanager
    async def storage_context(policy):
        yield storage

    monkeypatch.setattr(routes, "quarantine_storage", storage_context)
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/v1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://plane.test"
    ) as client:
        yield client, maker, storage


async def account(maker, tenant_id=None):
    tenant_id = tenant_id or uuid.uuid4()
    subject = str(uuid.uuid4())
    member_id, role_id = uuid.uuid4(), uuid.uuid4()
    async with maker() as session:
        if await session.get(Tenant, tenant_id) is None:
            session.add(
                Tenant(id=tenant_id, name=f"upload-{tenant_id}", is_active=True)
            )
            await session.flush()
        session.add(
            Role(id=role_id, tenant_id=tenant_id, name=str(role_id), permissions=[])
        )
        session.add(
            User(
                id=member_id,
                tenant_id=tenant_id,
                keycloak_sub=subject,
                email=f"{subject}@example.com",
                first_name="Model",
                last_name="Owner",
                gender="unspecified",
                is_active=True,
            )
        )
        await session.flush()
        group = await session.scalar(
            select(Group).where(Group.tenant_id == tenant_id, Group.name == "renter")
        )
        if group is None:
            group = Group(
                id=uuid.uuid4(), tenant_id=tenant_id, name="renter", role_id=role_id
            )
            session.add(group)
            await session.flush()
        session.add(
            UserGroupMembership(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                user_id=member_id,
                group_id=group.id,
            )
        )
        await session.commit()
    token = mint_tenant_session_jwt(
        claims={"sub": subject, "azp": "controlplane-frontend"}, tenant_id=tenant_id
    )
    from hypermesh_service.models import HypermeshModelStorageHealth

    async with maker() as session:
        if (
            await session.get(HypermeshModelStorageHealth, (tenant_id, "modeltest"))
            is None
        ):
            now = datetime.now(UTC)
            session.add(
                HypermeshModelStorageHealth(
                    tenant_id=tenant_id,
                    account="modeltest",
                    observed_at=now,
                    janitor_at=now,
                    physical_bytes=0,
                    version_count=0,
                    queue_age_seconds=0,
                    healthy=True,
                )
            )
            await session.commit()
    return {"Authorization": f"Bearer {token}"}, tenant_id, subject, member_id


def payload(size=10):
    return {
        "request_id": str(uuid.uuid4()),
        "name": "Private GGUF",
        "license": "mit",
        "files": [{"name": "weights.gguf", "size_bytes": size, "sha256": "a" * 64}],
    }


async def created(client, headers, body=None):
    response = await client.post(BASE, headers=headers, json=body or payload())
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    return response.json()["revision_id"]


async def test_concurrent_retries_return_one_durable_revision_and_sealing_survives_replacement(
    plane,
    monkeypatch,
):
    client, maker, storage = plane
    headers, tenant, _, _ = await account(maker)
    body = payload()
    results = await asyncio.gather(
        *(client.post(BASE, headers=headers, json=body) for _ in range(5))
    )
    assert all(result.status_code == 200 for result in results)
    revision = results[0].json()["revision_id"]
    assert {result.json()["revision_id"] for result in results} == {revision}
    path = f"{BASE}/{revision}"
    grant = await client.post(path + "/upload-grants", headers=headers)
    assert grant.status_code == 200
    from hypermesh_service.private_models.storage import blob_path as path_for
    from hypermesh_service.private_models.upload_broker import decode

    claims = decode(grant.json()["files"][0]["upload_token"])
    assert claims["revision"] == revision and claims["tenant"] == str(tenant)
    assert storage.grants == []  # No Azure write SAS escapes the control plane.
    blob_path = path_for(tenant, uuid.UUID(revision), 0)
    expires = datetime.fromisoformat(grant.json()["expires_at"])
    assert str(tenant) in blob_path and "weights.gguf" not in blob_path
    assert expires <= datetime.now(UTC) + timedelta(minutes=15)
    assert (await client.post(path + "/complete", headers=headers)).status_code == 409
    storage.files[blob_path] = {
        "version_id": "version-1",
        "etag": "etag-1",
        "size_bytes": 11,
    }
    assert (await client.post(path + "/complete", headers=headers)).status_code == 409
    storage.files[blob_path]["size_bytes"] = 10
    sealed = await client.post(path + "/complete", headers=headers)
    assert sealed.status_code == 200 and sealed.json()["state"] == "sealed"
    storage.files[blob_path] = {
        "version_id": "version-2",
        "etag": "etag-2",
        "size_bytes": 10,
    }
    async with httpx.AsyncClient(
        transport=client._transport, base_url="https://plane.test"
    ) as restarted:
        assert (
            await restarted.post(path + "/complete", headers=headers)
        ).json() == sealed.json()
        assert (
            await restarted.post(path + "/upload-grants", headers=headers)
        ).status_code == 409
    monkeypatch.setenv("HYPERMESH_MODEL_UPLOADS_ENABLED", "0")
    monkeypatch.delenv("HYPERMESH_MODEL_STORAGE_ACCOUNT")
    assert (
        await client.post(path + "/complete", headers=headers)
    ).json() == sealed.json()
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, uuid.UUID(revision))
        assert row.sealed_files[0]["version_id"] == "version-1"
        assert row.sealed_files[0]["expected_sha256"] == "a" * 64
        assert "sig=" not in str(row.manifest) + str(row.sealed_files)
    monkeypatch.setenv("HYPERMESH_MODEL_UPLOADS_ENABLED", "1")
    monkeypatch.setenv("HYPERMESH_MODEL_STORAGE_ACCOUNT", "modeltest")
    response = await client.post(
        BASE, headers=headers, json={**body, "name": "Changed"}
    )
    assert response.status_code == 409


async def test_owner_and_tenant_boundaries_and_live_role_revocation(plane):
    client, maker, _ = plane
    headers, tenant, _, member = await account(maker)
    other_headers, _, _, _ = await account(maker, tenant)
    foreign_headers, _, _, _ = await account(maker)
    revision = await created(client, headers)
    for unauthorized in (other_headers, foreign_headers):
        for suffix in ("", "/upload-grants", "/complete", "/abort"):
            operation = client.get if suffix == "" else client.post
            assert (
                await operation(f"{BASE}/{revision}{suffix}", headers=unauthorized)
            ).status_code == 404
        assert (await client.get(BASE, headers=unauthorized)).json() == []
    async with maker() as session:
        await session.execute(
            delete(UserGroupMembership).where(UserGroupMembership.user_id == member)
        )
        await session.commit()
    assert (await client.get(f"{BASE}/{revision}", headers=headers)).status_code == 403


async def test_tenant_quota_serializes_across_concurrent_owners(plane, monkeypatch):
    client, maker, _ = plane
    monkeypatch.setenv("HYPERMESH_MODEL_MAX_BYTES", "10")
    monkeypatch.setenv("HYPERMESH_MODEL_TENANT_QUOTA_BYTES", "10")
    a, tenant, _, _ = await account(maker)
    b, _, _, _ = await account(maker, tenant)
    results = await asyncio.gather(
        client.post(BASE, headers=a, json=payload()),
        client.post(BASE, headers=b, json=payload()),
    )
    assert sorted(result.status_code for result in results) == [200, 409]
    winner = next(result for result in results if result.status_code == 200)
    owner = a if results[0].status_code == 200 else b
    revision = winner.json()["revision_id"]
    assert (
        await client.post(f"{BASE}/{revision}/abort", headers=owner)
    ).status_code == 200
    assert (await client.post(BASE, headers=a, json=payload())).status_code == 409


async def test_expiry_and_configuration_change_do_not_mint_grants(plane, monkeypatch):
    client, maker, storage = plane
    headers, _, _, _ = await account(maker)
    revision = await created(client, headers)
    path = f"{BASE}/{revision}"
    monkeypatch.setenv("HYPERMESH_MODEL_STORAGE_ACCOUNT", "anotheraccount")
    assert (
        await client.post(path + "/upload-grants", headers=headers)
    ).status_code == 503
    monkeypatch.setenv("HYPERMESH_MODEL_STORAGE_ACCOUNT", "modeltest")
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, uuid.UUID(revision))
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    assert (await client.get(path, headers=headers)).json()["state"] == "expired"
    assert (
        await client.post(path + "/upload-grants", headers=headers)
    ).status_code == 409
    assert storage.grants == []


async def test_complete_rechecks_lowered_operational_size_limit(plane, monkeypatch):
    client, maker, storage = plane
    headers, tenant, _, _ = await account(maker)
    revision = await created(client, headers)
    from hypermesh_service.private_models.storage import blob_path

    storage.files[blob_path(tenant, uuid.UUID(revision), 0)] = {
        "version_id": "v1",
        "etag": "e1",
        "size_bytes": 10,
    }
    monkeypatch.setenv("HYPERMESH_MODEL_MAX_BYTES", "9")
    assert (
        await client.post(f"{BASE}/{revision}/complete", headers=headers)
    ).status_code == 413
    assert (await client.get(f"{BASE}/{revision}", headers=headers)).json()[
        "state"
    ] == "uploading"


async def test_create_retry_survives_disabled_or_lowered_policy(plane, monkeypatch):
    client, maker, _ = plane
    headers, _, _, _ = await account(maker)
    body = payload()
    original = await client.post(BASE, headers=headers, json=body)
    assert original.status_code == 200
    monkeypatch.setenv("HYPERMESH_MODEL_MAX_BYTES", "1")
    assert (
        await client.post(BASE, headers=headers, json=body)
    ).json() == original.json()
    monkeypatch.setenv("HYPERMESH_MODEL_UPLOADS_ENABLED", "0")
    monkeypatch.delenv("HYPERMESH_MODEL_STORAGE_ACCOUNT")
    assert (
        await client.post(BASE, headers=headers, json=body)
    ).json() == original.json()
    assert (
        await client.post(BASE, headers=headers, json={**body, "name": "changed"})
    ).status_code == 409


async def test_owner_cannot_reserve_other_renters_quota(plane, monkeypatch):
    client, maker, _ = plane
    monkeypatch.setenv("HYPERMESH_MODEL_MAX_BYTES", "10")
    monkeypatch.setenv("HYPERMESH_MODEL_TENANT_QUOTA_BYTES", "40")
    monkeypatch.setenv("HYPERMESH_MODEL_ACTIVE_UPLOAD_LIMIT", "5")
    a, tenant, _, _ = await account(maker)
    b, _, _, _ = await account(maker, tenant)
    assert (await client.post(BASE, headers=a, json=payload())).status_code == 200
    assert (await client.post(BASE, headers=a, json=payload())).status_code == 409
    assert (await client.post(BASE, headers=b, json=payload())).status_code == 200


async def test_completion_parallelism_is_bounded_and_manifest_order_preserved(plane):
    client, maker, storage = plane
    headers, _, _, _ = await account(maker)
    body = payload()
    body["files"] = [
        {**body["files"][0], "name": f"weights{index}.gguf"} for index in range(16)
    ]
    revision = (await client.post(BASE, headers=headers, json=body)).json()[
        "revision_id"
    ]
    active = maximum = 0

    async def properties(path):
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        await asyncio.sleep(0.01)
        active -= 1
        return {"blob_path": path, "version_id": "v1", "etag": "etag", "size_bytes": 10}

    storage.properties = properties
    result = await client.post(f"{BASE}/{revision}/complete", headers=headers)
    assert result.status_code == 200
    assert 1 < maximum <= 8
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, uuid.UUID(revision))
        assert [item["name"] for item in row.sealed_files] == [
            item["name"] for item in body["files"]
        ]


async def test_aborting_does_not_bypass_retained_metadata_limits(plane, monkeypatch):
    client, maker, _ = plane
    monkeypatch.setenv("HYPERMESH_MODEL_OWNER_REVISION_LIMIT", "2")
    monkeypatch.setenv("HYPERMESH_MODEL_TENANT_REVISION_LIMIT", "5")
    owner, tenant, _, _ = await account(maker)
    other, _, _, _ = await account(maker, tenant)
    original = None
    for _ in range(2):
        body = payload()
        result = await client.post(BASE, headers=owner, json=body)
        assert result.status_code == 200
        await client.post(f"{BASE}/{result.json()['revision_id']}/abort", headers=owner)
        original = body
    assert (await client.post(BASE, headers=owner, json=payload())).status_code == 409
    assert (await client.post(BASE, headers=owner, json=original)).json()[
        "state"
    ] == "aborted"
    assert (await client.post(BASE, headers=other, json=payload())).status_code == 200


@pytest.mark.parametrize("kind", ["user", "group"])
async def test_durable_ban_revokes_existing_token_and_fresh_upload_grants(plane, kind, owner_bans):
    client, maker, storage = plane
    headers, tenant, _, member = await account(maker)
    revision = await created(client, headers)
    async with maker() as session:
        subject = (
            member
            if kind == "user"
            else await session.scalar(
                select(UserGroupMembership.group_id).where(
                    UserGroupMembership.user_id == member
                )
            )
        )
    owner_bans.add((tenant, kind, subject))
    for path in (BASE, f"{BASE}/{revision}/upload-grants"):
        response = await client.post(
            path, headers=headers, json=payload() if path == BASE else None
        )
        assert response.status_code == 403
    assert storage.grants == []


async def test_retained_file_entry_quota_reserves_mutex_and_data_versions(
    plane, monkeypatch
):
    client, maker, _ = plane
    headers, _, _, _ = await account(maker)
    monkeypatch.setenv("HYPERMESH_MODEL_OWNER_ENTRY_LIMIT", "128")
    body = payload()
    body["files"] = [
        {
            "name": f"part-{index}.gguf" if index == 0 else f"part-{index}.json",
            "size_bytes": 1,
            "sha256": "a" * 64,
        }
        for index in range(64)
    ]
    revision = await created(client, headers, body)
    assert (
        await client.post(f"{BASE}/{revision}/abort", headers=headers)
    ).status_code == 200
    body["request_id"] = str(uuid.uuid4())
    result = await client.post(BASE, headers=headers, json=body)
    assert result.status_code == 409
    assert "file-entry quota" in result.json()["detail"]


async def test_shared_account_entry_quota_serializes_distinct_tenants(plane, monkeypatch):
    from hypermesh_service.models import HypermeshModelAccountBudget
    client, maker, _ = plane
    first, _, _, _ = await account(maker)
    second, _, _, _ = await account(maker)
    monkeypatch.setenv("HYPERMESH_MODEL_STORAGE_ACCOUNT", "quotatest")
    monkeypatch.setenv("HYPERMESH_MODEL_VERSION_BUDGET", "100")
    monkeypatch.setenv("HYPERMESH_MODEL_OWNER_ENTRY_LIMIT", "24")
    async with maker() as session:
        from sqlalchemy.dialects.postgresql import insert
        await session.execute(insert(HypermeshModelAccountBudget).values(account="quotatest", reserved_entries=48)
            .on_conflict_do_update(index_elements=[HypermeshModelAccountBudget.account], set_={"reserved_entries": 48}))
        await session.commit()
    results = await asyncio.gather(*(client.post(BASE, headers=headers, json=payload()) for headers in [first, second]))
    assert sorted(result.status_code for result in results) == [200, 409]
    denied = next(result for result in results if result.status_code == 409)
    assert "Shared model account entry quota" in denied.json()["detail"]
    async with maker() as session:
        assert (await session.get(HypermeshModelAccountBudget, "quotatest")).reserved_entries == 50




async def test_tenant_cascade_is_refused_until_revision_cleanup_completes(plane):
    import pytest
    import sqlalchemy as sa
    from sqlalchemy.exc import DBAPIError

    client, maker, _ = plane
    headers, tenant, _, _ = await account(maker)
    revision = await created(client, headers)
    async with maker() as session:
        with pytest.raises(DBAPIError, match="finished storage cleanup"):
            await session.execute(sa.text("DELETE FROM tenants WHERE id = :id"), {"id": tenant})
        await session.rollback()
    async with maker() as session:
        # The record the worker needs to finish cleanup is intact.
        assert await session.get(HypermeshModelRevision, uuid.UUID(revision)) is not None
        await session.execute(
            sa.text("UPDATE hypermesh_model_revisions SET state = 'deleted' WHERE id = :id"), {"id": revision}
        )
        await session.execute(sa.text("DELETE FROM tenants WHERE id = :id"), {"id": tenant})
        await session.commit()
        assert await session.get(HypermeshModelRevision, uuid.UUID(revision)) is None
