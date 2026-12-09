"""Verified account closure drains only the bound owner's hosts."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, Request
from sqlalchemy.ext.asyncio import async_sessionmaker

from hypermesh_service import account_lifecycle, machine_identity
from hypermesh_service.domain.models import CertJob, JobKind, Lease, LeaseKind, LeaseStatus, placement_blocked
from hypermesh_service.models import HypermeshDevice, HypermeshJob, HypermeshLease
from hypermesh_service.owner_host_retirement import retire_drained_hosts
from hypermesh_service.persist import SqlPersistSession
from hypermesh_service.private_models import database
from hypermesh_service.store import HypermeshStore
from test_fleet_management import device_for
from test_host_registration_postgres import account

BASE = "/api/v1/hypermesh/internal/account-lifecycle"
pytestmark = pytest.mark.integration


@pytest.fixture
async def endpoint(async_engine, monkeypatch):
    maker = async_sessionmaker(async_engine, expire_on_commit=False, autoflush=False)

    def authorized(headers, *, mutation=False):
        return mutation and headers.get("X-Account-Lifecycle") == "authorized"

    async def scope(*, subject, closed_at, tenant_id):
        return {"renter_ids": [], "keys_complete": True, "renter_alias_ambiguous": False}

    monkeypatch.setattr(account_lifecycle, "authorized_call", authorized)
    monkeypatch.setattr(account_lifecycle, "closure_scope", scope)
    monkeypatch.setattr(database, "get_session_maker", lambda: maker)
    app = FastAPI()
    app.include_router(account_lifecycle.router, prefix="/api/v1")

    @app.middleware("http")
    async def tenant(request: Request, call_next):
        request.state.tenant_id = uuid.UUID(request.headers["X-Tenant-ID"])
        return await call_next(request)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://plane.test"
    ) as client:
        yield client, maker


@pytest.mark.asyncio
async def test_close_owner_drains_running_lease_before_deenrolling(
    endpoint, migrated_postgres, monkeypatch,
):
    client, maker = endpoint
    owner = await account(maker)
    tenant = owner["tenant_id"]
    other = await account(maker, tenant_id=tenant)
    host = await device_for(maker, owner)
    neighbor = await device_for(maker, other)
    closed_at = datetime.now(UTC)
    lease_id = uuid.uuid4()
    async with maker() as session, session.begin():
        session.add(HypermeshLease(
            id=lease_id, tenant_id=tenant, device_id=host.id, host_org_id=owner["org_id"],
            kind="p1_hardware", status="active", renter_user_id=other["member_id"],
            class_id=host.class_id, reserved_hours=1, created_at=closed_at, activated_at=closed_at,
        ))
    revoke = AsyncMock()
    monkeypatch.setattr(machine_identity, "revoke_retired_host", revoke)
    persist = SqlPersistSession.from_url(migrated_postgres)
    try:
        store = HypermeshStore(persist)
        response = await client.post(
            f"{BASE}/close-owner",
            headers={"X-Account-Lifecycle": "authorized", "X-Tenant-ID": str(tenant)},
            json={"subject": owner["subject"], "closed_at": closed_at.isoformat()},
        )
        assert response.status_code == 200, response.text
        assert response.json()["new_selling_disabled"] is True
        assert response.json()["device_ids"] == [str(host.id)]
        assert placement_blocked(store.devices_for(tenant)[host.id])
        assert not placement_blocked(store.devices_for(tenant)[neighbor.id])

        await retire_drained_hosts(store, tenant)
        revoke.assert_not_awaited()
        async with maker() as session, session.begin():
            row = await session.get(HypermeshDevice, host.id)
            active = await session.get(HypermeshLease, lease_id)
            assert row.enrolled
            assert row.owner_close_requested_at == closed_at
            assert row.sell_state == "selling"
            assert active.status == "active" and active.failed_at is None
            active.status = "ended"
            active.ended_at = datetime.now(UTC)

        await retire_drained_hosts(store, tenant)
        await retire_drained_hosts(store, tenant)
        revoke.assert_awaited_once_with(tenant, host.id)
        async with maker() as session:
            row = await session.get(HypermeshDevice, host.id)
            ended = await session.get(HypermeshLease, lease_id)
            assert not row.enrolled and row.archived_at is not None
            assert row.owner_close_requested_at is None and row.sell_state == "off"
            assert ended.status == "ended" and ended.failed_at is None
            assert (await session.get(HypermeshDevice, neighbor.id)).enrolled
    finally:
        persist.dispose()


@pytest.mark.asyncio
async def test_lab_pull_and_soak_claim_has_one_winner_across_replicas(endpoint, migrated_postgres):
    _, maker = endpoint
    owner = await account(maker)
    tenant = owner["tenant_id"]
    host = await device_for(maker, owner)
    async with maker() as session, session.begin():
        row = await session.get(HypermeshDevice, host.id)
        row.lab = True

    persist = SqlPersistSession.from_url(migrated_postgres)
    try:
        first, second = HypermeshStore(persist), HypermeshStore(persist)
        device = first.devices_for(tenant)[host.id]

        def claim(store, catalog):
            pull = CertJob(
                id=uuid.uuid4(), tenant_id=tenant, device_id=host.id,
                kind=JobKind.LAB_PULL, catalog_id=catalog, created_at=datetime.now(UTC),
            )
            soak = CertJob(
                id=uuid.uuid4(), tenant_id=tenant, device_id=host.id,
                kind=JobKind.PATH_B, catalog_id=catalog, created_at=datetime.now(UTC),
                environment_hash=device.observed_environment_hash,
            )
            return store.reserve_lab_jobs(device, (pull, soak))

        results = await asyncio.gather(
            asyncio.to_thread(claim, first, "catalog-first"),
            asyncio.to_thread(claim, second, "catalog-second"),
        )
        assert sorted(results) == [False, True]
        offer = Lease(
            id=uuid.uuid4(), tenant_id=tenant, device_id=host.id,
            kind=LeaseKind.P1_HARDWARE, status=LeaseStatus.OFFERED,
            renter_user_id=owner["member_id"], class_id=host.class_id,
            reserved_hours=1, created_at=datetime.now(UTC),
        )
        assert not second.add_lease_unless_lab_reserved(offer)
        from sqlalchemy import select

        async with maker() as session:
            jobs = list(await session.scalars(select(HypermeshJob).where(
                HypermeshJob.tenant_id == tenant, HypermeshJob.device_id == host.id,
            )))
            assert {job.kind for job in jobs} == {"lab_pull", "path_b"}
            assert len(jobs) == 2 and len({job.catalog_id for job in jobs}) == 1
            assert (await session.get(HypermeshDevice, host.id)).sell_state == "selling"
    finally:
        persist.dispose()
