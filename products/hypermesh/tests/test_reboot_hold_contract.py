"""Older heartbeats cannot clear an observed host reboot hold."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, update
from sqlalchemy.orm import sessionmaker

from conftest import agent_headers, enroll_seed_secret
from host_fixture import FYBER_AGX_DEVICE_ID
from hypermesh_service.domain.models import AgentHealth, DeviceHealth, Lease, LeaseStatus
from hypermesh_service.host_certification import device_available_to_schedule
from hypermesh_service.persist import SqlPersistSession
from hypermesh_service.seed import MARKETPLACE_TENANT_ID
from hypermesh_service.store import HypermeshStore
from hypermesh_service.models import HypermeshDevice
from test_host_registration_postgres import account, plane


@pytest.fixture
def _stub_missing_billing_owner():
    # The heartbeat contract does not use the optional billing owner.
    pass


@pytest.fixture
def payment_client():
    return object()


async def test_heartbeat_requires_explicit_post_reboot_readiness(http_client, app, tenant_headers, monkeypatch):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    tid, identifier = MARKETPLACE_TENANT_ID, FYBER_AGX_DEVICE_ID
    store = app.state.hm_store
    headers = agent_headers(tenant_headers, secret)
    import asyncio
    from threading import Event, get_ident

    loop = asyncio.get_running_loop()
    loop_thread = get_ident()
    writes = set()

    def watch(name):
        original = getattr(store._persist, name)

        def checked(*args, **kwargs):
            assert get_ident() != loop_thread
            # A transaction holding the row needs the HTTP loop to resume.
            released = Event()
            loop.call_soon_threadsafe(released.set)
            assert released.wait(5)
            writes.add(name)
            return original(*args, **kwargs)

        monkeypatch.setattr(store._persist, name, checked)

    watch("set_reboot_hold")
    watch("upsert_heartbeat")
    for report, expected in [
        ({"reboot_required": True, "post_reboot_ready": False}, True),
        ({}, True),
        ({"reboot_required": False}, True),
        ({"reboot_required": False, "post_reboot_ready": False}, True),
        ({"reboot_required": True, "post_reboot_ready": True}, True),
        ({"reboot_required": False, "post_reboot_ready": True}, False),
    ]:
        reply = await http_client.post("/api/v1/hypermesh/agent/heartbeat", headers=headers, json={
            "device_id": str(identifier), "sell_state": "selling", "health": report,
        })
        assert reply.status_code == 200, reply.text
        assert reply.json()["certification_state"] == reply.json()["path_b_state"]
        device = store.devices_for(tid)[identifier]
        assert device.reboot_required is expected
        assert device.to_host_status().reboot_required is expected
        if expected:
            assert not device_available_to_schedule(device)
    assert writes == {"set_reboot_hold", "upsert_heartbeat"}
    writes.clear()
    reply = await http_client.post("/api/v1/hypermesh/agent/heartbeat", headers=headers,
                                   json={"device_id": str(identifier), "sell_state": "selling"})
    assert reply.status_code == 200, reply.text
    assert "upsert_heartbeat" in writes


async def test_reboot_hold_blocks_atomic_offer_and_survives_stale_writes(plane, migrated_postgres):
    _, maker = plane
    owner = await account(maker)
    tenant, device_id = owner["tenant_id"], uuid4()
    now = datetime.now(UTC)
    async with maker() as session, session.begin():
        session.add(HypermeshDevice(
            id=device_id, tenant_id=tenant, host_org_id=owner["org_id"], class_id="agx-large",
            serial=str(device_id), path_a={"sku": "AGX", "vendor": "NVIDIA", "module": "Orin", "identity": "fixture"},
            created_at=now, enrolled=True,
            sell_state="selling", path_b_state="green", loaded_instance_state="none",
        ))

    engine = create_engine(migrated_postgres)
    try:
        writer, observer = HypermeshStore(), HypermeshStore()
        # Inspect tenant-scoped owner reads without globally hydrating other
        # contracts’ synthetic rows from the shared PostgreSQL fixture.
        writer._persist = SqlPersistSession(sessionmaker(engine))
        observer._persist = SqlPersistSession(sessionmaker(engine))
        stale = observer.devices_for(tenant)[device_id]
        writer.observe_reboot_health(stale, AgentHealth(reboot_required=True))
        # A replica holding the pre-heartbeat snapshot cannot release the hold.
        observer.devices_for(tenant)[device_id] = stale
        assert observer.devices_for(tenant)[device_id].reboot_required
        offer = Lease(
            id=uuid4(), tenant_id=tenant, renter_user_id=owner["member_id"],
            host_org_id=owner["org_id"], class_id="agx-large", device_id=device_id,
            kind="p1_hardware", status="offered", reserved_hours=1, created_at=now,
        )
        assert not observer.add_lease_unless_lab_reserved(offer)
        assert observer.lease_by_id(tenant, offer.id) is None
        writer.observe_reboot_health(stale, AgentHealth(reboot_required=False, post_reboot_ready=True))
        assert observer.add_lease_unless_lab_reserved(offer)
        observer.leases_for(tenant)[offer.id] = offer.model_copy(update={"status": LeaseStatus.PAID})
        assert writer._persist.host_privacy(tenant, device_id, owner["org_id"], True)
        assert not observer.claim_lease_transition(
            tenant, offer.id, expect_status=LeaseStatus.PAID, status=LeaseStatus.STARTING,
        )
        assert writer._persist.host_privacy(tenant, device_id, owner["org_id"], False) is False
        assert observer.claim_lease_transition(
            tenant, offer.id, expect_status=LeaseStatus.PAID, status=LeaseStatus.STARTING,
        )
        assert writer._persist.host_privacy(tenant, device_id, owner["org_id"], True)
        writer.observe_reboot_health(stale, AgentHealth(reboot_required=True))

        def claim_activation():
            return observer.claim_lease_transition(
                tenant, offer.id, expect_status=LeaseStatus.STARTING, status=LeaseStatus.ACTIVE,
            )

        assert not claim_activation()
        assert observer.lease_by_id(tenant, offer.id).status is LeaseStatus.STARTING
        writer.observe_reboot_health(stale, AgentHealth(reboot_required=False, post_reboot_ready=True))
        assert claim_activation()

        delayed = observer.devices_for(tenant)[device_id].model_copy(update={"last_heartbeat_at": now})
        await observer.save_agent_device(delayed)
        assert observer.devices_for(tenant)[device_id].last_heartbeat_at == now
        async with maker() as session, session.begin():
            from sqlalchemy import text
            await session.execute(text("SELECT set_config('app.current_tenant_id', :tid, true)"), {"tid": str(tenant)})
            await session.execute(update(HypermeshDevice).where(
                HypermeshDevice.tenant_id == tenant, HypermeshDevice.id == device_id,
            ).values(enrolled=False, archived_at=now, device_secret_hash=None, credential_prefix=None))
        health = DeviceHealth(tenant_id=tenant, device_id=device_id, received_at=now)
        with pytest.raises(HTTPException) as rejected:
            await observer.save_heartbeat(delayed, health)
        assert rejected.value.status_code == 409
        with pytest.raises(HTTPException) as rejected:
            await observer.save_agent_device(delayed)
        assert rejected.value.status_code == 409
        assert not observer.devices_for(tenant)[device_id].enrolled
    finally:
        engine.dispose()
