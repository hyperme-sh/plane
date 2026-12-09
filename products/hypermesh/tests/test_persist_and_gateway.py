from __future__ import annotations
from hypermesh_service.seed import LLAMA_8B_HASH
from host_fixture import FYBER_AGX_DEVICE_ID, FYBER_AGX_SERIAL

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from hypermesh_service.domain.models import (
    INSTANCE_NOT_READY,
    HardwareClassId,
    IssuedTicket,
    JobKind,
    JobStatus,
    Lease,
    LeaseKind,
    LeaseStatus,
    P1_NO_BOX,
    P2_NOTHING_CERTIFIED,
    SellState,
    TunnelStatus,
)
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.seed import (CATALOG_LLAMA_8B, FYBER_TEST_GATEWAY_ID, MARKETPLACE_TENANT_ID)
from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME
from hypermesh_service.store import HypermeshStore, new_seeded_store
from hypermesh_service.tunnels import (
    allocate_tunnel,
    detach_lease_ticket,
    revoke_expired_tunnels,
    wg_endpoint,
)
from conftest import internal_settle_headers, agent_headers, enroll_seed_secret, DEFAULT_RENTER_SUB


def test_seeded_device_persist_row_fits_hypermesh_device():
    """A device upsert must construct the ORM row. A stray key crash-loops boot."""

    from hypermesh_service.models import HypermeshDevice

    from hypermesh_service.persist import _sql_row, dump_for_persist

    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    row = _sql_row("devices", dump_for_persist(device))
    columns = {column.key for column in HypermeshDevice.__table__.columns}
    assert set(row) - columns == set()
    assert row["wg_public_key"] is None
    assert row["serial"] == FYBER_AGX_SERIAL
    HypermeshDevice(**row)


def test_sql_row_keeps_lease_contract_id():
    from hypermesh_service.persist import _sql_row

    cid = uuid.uuid4()
    row = _sql_row(
        "leases",
        {
            "id": uuid.uuid4(),
            "tenant_id": MARKETPLACE_TENANT_ID,
            "kind": "p1_hardware",
            "status": "offered",
            "renter_user_id": uuid.uuid4(),
            "class_id": "agx-large",
            "reserved_hours": 1,
            "created_at": datetime.now(UTC),
            "purpose": "renter",
            "contract_id": cid,
            "token_count": 0,
            "loaded_hours": 0,
        },
    )
    assert row["contract_id"] == cid


def test_persist_survives_new_store_session():
    session = MemoryPersistSession()
    first = new_seeded_store(session)
    device = first.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    first.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device.model_copy(
        update={"last_uptime_s": 42, "last_thermal_c": 47.5, "sell_state": SellState.PAUSED}
    )
    catalog = first.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    assert catalog.file_hash == LLAMA_8B_HASH
    assert catalog.image_ref == SEEDED_LLAMA_RUNTIME
    assert FYBER_TEST_GATEWAY_ID in first.gateways_for(MARKETPLACE_TENANT_ID)

    second = HypermeshStore(session)
    restored = second.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    assert restored.serial == FYBER_AGX_SERIAL
    assert restored.last_uptime_s == 42
    assert restored.last_thermal_c == 47.5
    assert restored.sell_state is SellState.PAUSED
    assert second.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B].file_hash == LLAMA_8B_HASH
    assert (
        second.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B].image_ref
        == SEEDED_LLAMA_RUNTIME
    )
    oci = "ghcr.io/hyperme-sh/llama-runtime:operator-fixture"
    gguf = "sha256:bartowski-q4-k-m"
    first.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B] = catalog.model_copy(
        update={"image_ref": oci, "file_hash": gguf, "certified": True}
    )
    third = HypermeshStore(session)
    pinned = third.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    assert pinned.image_ref == oci
    assert pinned.file_hash == gguf
    assert pinned.certified is True
    assert "agx-large" in second.classes_for(MARKETPLACE_TENANT_ID)
    assert HardwareClassId.THOR in second.classes_for(MARKETPLACE_TENANT_ID)
    assert second.classes_for(MARKETPLACE_TENANT_ID)[HardwareClassId.THOR].public_sku is False
    assert FYBER_TEST_GATEWAY_ID in second.gateways_for(MARKETPLACE_TENANT_ID)


def test_persist_survives_signed_ticket_and_revoke():
    session = MemoryPersistSession()
    first = new_seeded_store(session)
    lease_id = uuid.uuid4()
    issued = IssuedTicket(
        lease_id=lease_id,
        device_id=FYBER_AGX_DEVICE_ID,
        assigned_gateway_id=FYBER_TEST_GATEWAY_ID,
        client_address="10.77.0.2/32",
        status="active",
        exp=datetime.now(UTC) + timedelta(hours=1),
        ticket="hm1.test.ticket",
    )
    first.tickets_for(MARKETPLACE_TENANT_ID)[lease_id] = issued
    first.revoked_tickets_for(MARKETPLACE_TENANT_ID).add(uuid.uuid4())

    second = HypermeshStore(session)
    restored = second.tickets_for(MARKETPLACE_TENANT_ID)[lease_id]
    assert restored.ticket == "hm1.test.ticket"
    assert restored.client_address == "10.77.0.2/32"
    assert restored.assigned_gateway_id == FYBER_TEST_GATEWAY_ID
    assert restored.purpose == "renter"
    assert len(second.revoked_tickets_for(MARKETPLACE_TENANT_ID)) == 1


def test_persist_snapshot_roundtrip_keeps_live_rows():
    session = MemoryPersistSession()
    store = new_seeded_store(session)
    snap = store.dump()
    revived = HypermeshStore(MemoryPersistSession(snap))
    assert FYBER_AGX_DEVICE_ID in revived.devices_for(MARKETPLACE_TENANT_ID)
    assert CATALOG_LLAMA_8B in revived.catalog_for(MARKETPLACE_TENANT_ID)


def test_second_lease_reuses_host_peer_keys_and_address():
    store = new_seeded_store()
    first_lease = uuid.uuid4()
    second_lease = uuid.uuid4()
    first = allocate_tunnel(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        lease_id=first_lease,
        device_id=FYBER_AGX_DEVICE_ID,
        reserved_hours=1,
    )
    assert first.status is TunnelStatus.ALLOCATED
    assert first.peer_private_key is None
    assert first.expires_at is None
    assert first.assigned_gateway_id == FYBER_TEST_GATEWAY_ID
    detach_lease_ticket(store, MARKETPLACE_TENANT_ID, first_lease)
    kept = store.tunnels_for(MARKETPLACE_TENANT_ID)[first.id]
    assert kept.status is TunnelStatus.ALLOCATED
    assert kept.lease_id is None
    assert kept.peer_private_key == first.peer_private_key
    assert kept.server_private_key == first.server_private_key

    second = allocate_tunnel(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        lease_id=second_lease,
        device_id=FYBER_AGX_DEVICE_ID,
        reserved_hours=8,
    )
    assert second.id == first.id
    assert second.lease_id == second_lease
    assert second.peer_private_key == first.peer_private_key
    assert second.server_public_key == first.server_public_key
    assert second.client_address == first.client_address
    assert second.endpoint == first.endpoint
    assert second.expires_at is None
    assert len(store.tunnels_for(MARKETPLACE_TENANT_ID)) == 1


def test_revoke_expired_does_not_kill_host_peer():
    store = new_seeded_store()
    lease_id = uuid.uuid4()
    tunnel = allocate_tunnel(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        lease_id=lease_id,
        device_id=FYBER_AGX_DEVICE_ID,
        reserved_hours=1,
    )
    store.tunnels_for(MARKETPLACE_TENANT_ID)[tunnel.id] = tunnel.model_copy(
        update={"expires_at": datetime.now(UTC) - timedelta(hours=2)}
    )
    revoke_expired_tunnels(store, MARKETPLACE_TENANT_ID, now=datetime.now(UTC))
    kept = store.tunnels_for(MARKETPLACE_TENANT_ID)[tunnel.id]
    assert kept.status is TunnelStatus.ALLOCATED
    assert kept.peer_private_key == tunnel.peer_private_key


def test_revoke_expired_drops_ticket_and_enqueues_stop():
    store = new_seeded_store()
    lease_id = uuid.uuid4()
    tunnel = allocate_tunnel(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        lease_id=lease_id,
        device_id=FYBER_AGX_DEVICE_ID,
    )
    store.leases_for(MARKETPLACE_TENANT_ID)[lease_id] = Lease(
        id=lease_id,
        tenant_id=MARKETPLACE_TENANT_ID,
        kind=LeaseKind.P2_LOADED_MODEL,
        status=LeaseStatus.ACTIVE,
        renter_user_id=uuid.uuid4(),
        class_id="agx-large",
        catalog_id=CATALOG_LLAMA_8B,
        device_id=FYBER_AGX_DEVICE_ID,
        reserved_hours=1,
        created_at=datetime.now(UTC),
    )
    store.tickets_for(MARKETPLACE_TENANT_ID)[lease_id] = IssuedTicket(
        lease_id=lease_id,
        device_id=FYBER_AGX_DEVICE_ID,
        assigned_gateway_id=FYBER_TEST_GATEWAY_ID,
        client_address=tunnel.client_address,
        exp=datetime.now(UTC) - timedelta(minutes=1),
        ticket="expired-ticket",
    )
    revoke_expired_tunnels(store, MARKETPLACE_TENANT_ID, now=datetime.now(UTC))
    assert lease_id not in store.tickets_for(MARKETPLACE_TENANT_ID)
    assert lease_id in store.revoked_tickets_for(MARKETPLACE_TENANT_ID)
    kept = store.tunnels_for(MARKETPLACE_TENANT_ID)[tunnel.id]
    assert kept.status is TunnelStatus.ALLOCATED
    assert kept.lease_id is None
    stops = [
        job
        for job in store.jobs_for(MARKETPLACE_TENANT_ID).values()
        if job.kind is JobKind.LEASE_STOP and job.lease_id == lease_id
    ]
    assert len(stops) == 1
    assert stops[0].status is JobStatus.PENDING


def test_tunnel_endpoint_uses_env_not_lab_ip(monkeypatch):
    monkeypatch.setenv("HYPERMESH_WG_ENDPOINT", "wg.test.hyperme.sh:51820")
    assert wg_endpoint() == "wg.test.hyperme.sh:51820"
    assert "10.77.0.1" not in wg_endpoint()
    monkeypatch.setenv("HYPERMESH_WG_ENDPOINT", "gateway.example.test:51820")
    assert wg_endpoint() == "gateway.example.test:51820"
    assert wg_endpoint() != "10.77.0.1:51820"


@pytest.mark.asyncio
async def test_tunnel_endpoint_from_env_on_allocate(http_client, tenant_headers, monkeypatch):
    monkeypatch.setenv("HYPERMESH_WG_ENDPOINT", "gateway.test.hyperme.sh:51820")
    renter = uuid.uuid4()
    offered = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()),
            "kind": "p1_hardware",
            "class_id": "agx-large",
            "renter_user_id": DEFAULT_RENTER_SUB,
        },
    )
    lease = offered.json()
    await http_client.post(
        "/api/v1/hypermesh/internal/payment-succeeded",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={
            "tenant_id": str(MARKETPLACE_TENANT_ID),
            "billing_record_id": lease["billing_record_id"],
            "amount_cents": 800,
            "currency": "usd",
            "user_id": str(renter),
        },
    )
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    from hypermesh_service.tunnels import generate_wg_keypair

    _, host_pub = generate_wg_keypair()
    posted = await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/peer",
        headers=headers,
        json={"peer_public_key": host_pub},
    )
    assert posted.status_code == 200, posted.text
    tunnel = await http_client.get(
        "/api/v1/hypermesh/agent/tunnel",
        headers=headers,
    )
    assert tunnel.status_code == 200
    assert tunnel.json()["endpoint"] == "gateway.test.hyperme.sh:51820"
    assert tunnel.json()["endpoint"] != "10.77.0.1:51820"
    assert tunnel.json()["peer_public_key"] == host_pub
    assert "peer_private_key" not in tunnel.json()


@pytest.mark.asyncio
async def test_p1_thor_lease_is_404_same_as_unknown(http_client, tenant_headers):
    renter = uuid.uuid4()
    payload = {"request_id": str(uuid.uuid4()),
        "kind": "p1_hardware",
        "class_id": "thor",
        "renter_user_id": DEFAULT_RENTER_SUB,
    }
    hidden = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=payload,
    )
    unknown = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={**payload, "class_id": "not-a-class"},
    )
    assert hidden.status_code == 404
    assert hidden.json()["detail"] == "Hardware class not found"
    assert unknown.status_code == 404
    assert unknown.json()["detail"] == "Hardware class not found"
    assert hidden.json() == unknown.json()


@pytest.mark.asyncio
async def test_p1_409_no_box_available(http_client, tenant_headers):
    renter = uuid.uuid4()
    offered = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()),
            "kind": "p1_hardware",
            "class_id": "nx-volume",
            "renter_user_id": DEFAULT_RENTER_SUB,
        },
    )
    assert offered.status_code == 409
    assert offered.json()["detail"] == P1_NO_BOX
    assert "path b" not in offered.text.lower()


@pytest.mark.asyncio
async def test_p2_409_nothing_certified(http_client, tenant_headers):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    job = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "instance_check"},
    )
    await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{job.json()['id']}/result",
        headers=agent_headers(tenant_headers, secret),
        json={"passed": False},
    )
    renter = uuid.uuid4()
    offered = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()),
            "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B,
            "renter_user_id": DEFAULT_RENTER_SUB,
        },
    )
    assert offered.status_code == 409
    assert offered.json()["detail"] == P2_NOTHING_CERTIFIED
    assert "path b" not in offered.text.lower()
    assert "soak" not in offered.text.lower()


@pytest.mark.asyncio
async def test_chat_instance_not_ready(http_client, tenant_headers):
    renter = uuid.uuid4()
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()),
            "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B,
            "renter_user_id": DEFAULT_RENTER_SUB,
        },
    )
    lease = created.json()
    chat = await http_client.post(
        "/api/v1/hypermesh/renter/chat/completions",
        headers=tenant_headers,
        json={"lease_id": lease["id"], "messages": [{"role": "user", "content": "hi"}]},
    )
    assert chat.status_code == 409
    assert chat.json()["detail"] == INSTANCE_NOT_READY
    assert "path b" not in chat.text.lower()
    assert "agent" not in chat.text.lower()


@pytest.mark.asyncio
async def test_gateway_issue_only_on_internal_gateways(http_client, tenant_headers):
    old_get = await http_client.get("/api/v1/hypermesh/gateways", headers=tenant_headers)
    old_post = await http_client.post(
        "/api/v1/hypermesh/gateways",
        headers=tenant_headers,
        params={"name": "fyber-test-gateway"},
    )
    assert old_get.status_code == 404
    assert old_post.status_code == 404

    listed = await http_client.get("/api/v1/hypermesh/internal/gateways", headers=tenant_headers)
    assert listed.status_code == 200
    assert any(row["id"] == str(FYBER_TEST_GATEWAY_ID) for row in listed.json())
    assert any(row["name"] == "fyber-test-gateway" for row in listed.json())
    assert all("service_secret" not in row for row in listed.json())
    assert "hm_gw_" not in listed.text

    refused = await http_client.post(
        "/api/v1/hypermesh/internal/gateways",
        headers=tenant_headers,
        params={"name": "fyber-test-gateway"},
    )
    assert refused.status_code == 401

    issued = await http_client.post(
        "/api/v1/hypermesh/internal/gateways",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        params={"name": "fyber-test-gateway"},
    )
    assert issued.status_code == 201
    secret = issued.json()["service_secret"]
    assert secret.startswith("hm_gw_")

    denied = await http_client.get("/api/v1/hypermesh/gateway/tunnels", headers=tenant_headers)
    assert denied.status_code == 401
    ok = await http_client.get(
        "/api/v1/hypermesh/gateway/tunnels",
        headers={**tenant_headers, "Authorization": f"Bearer {secret}"},
    )
    assert ok.status_code == 200


@pytest.mark.asyncio
async def test_gateway_metrics_same_id_does_not_double_count(http_client, tenant_headers):
    issued = await http_client.post(
        "/api/v1/hypermesh/internal/gateways",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        params={"name": "fyber-test-gateway"},
    )
    assert issued.status_code == 201, issued.text
    secret = issued.json()["service_secret"]
    metric_id = str(uuid.uuid4())
    body = {
        "id": metric_id,
        "bytes_in": 12,
        "bytes_out": 4,
        "handshake_count": 1,
    }
    headers = {**tenant_headers, "Authorization": f"Bearer {secret}"}
    first = await http_client.post(
        "/api/v1/hypermesh/gateway/metrics",
        headers=headers,
        json=body,
    )
    second = await http_client.post(
        "/api/v1/hypermesh/gateway/metrics",
        headers=headers,
        json={**body, "bytes_in": 99},
    )
    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert first.json()["id"] == metric_id
    assert second.json()["id"] == metric_id
    assert second.json()["bytes_in"] == 12


async def _offer_and_pay_p2(http_client, tenant_headers, renter: uuid.UUID) -> dict:
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()),
            "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B,
            "renter_user_id": DEFAULT_RENTER_SUB,
        },
    )
    assert created.status_code == 201, created.text
    lease = created.json()
    paid = await http_client.post(
        "/api/v1/hypermesh/internal/payment-succeeded",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={
            "tenant_id": str(MARKETPLACE_TENANT_ID),
            "billing_record_id": lease["billing_record_id"],
            "amount_cents": 1800,
            "currency": "usd",
            "user_id": str(renter),
        },
    )
    assert paid.status_code == 200, paid.text
    return paid.json()


async def _pull_job(http_client, headers: dict) -> dict:
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert pulled.status_code == 200, pulled.text
    return pulled.json()


@pytest.mark.asyncio
async def test_host_peer_survives_lease_stop_and_is_reused(
    http_client, tenant_headers, app
):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    first = await _offer_and_pay_p2(http_client, tenant_headers, uuid.uuid4())
    from hypermesh_service.tunnels import generate_wg_keypair

    _, host_pub = generate_wg_keypair()
    posted = await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/peer",
        headers=headers,
        json={"peer_public_key": host_pub},
    )
    assert posted.status_code == 200, posted.text
    tunnel = await http_client.get("/api/v1/hypermesh/agent/tunnel", headers=headers)
    assert tunnel.status_code == 200
    first_peer = tunnel.json()
    assert first_peer["status"] == "allocated"
    assert first_peer["lease_id"] == first["id"]
    assert "peer_private_key" not in first_peer
    assert first_peer["endpoint"] == "wg.test.hyperme.sh:51820"

    start = await _pull_job(http_client, headers)
    assert start["kind"] == "lease_start"
    await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{start['job_id']}/result",
        headers=headers,
        json={"passed": True, "image_hash": LLAMA_8B_HASH},
    )
    ack = await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/ack",
        headers=headers,
        json={"applied": True},
    )
    assert ack.status_code == 200, ack.text
    active = await http_client.get(
        f"/api/v1/hypermesh/leases/{first['id']}",
        headers=tenant_headers,
    )
    assert active.json()["status"] == "active"

    from conftest import mark_reserved_window_delivered
    mark_reserved_window_delivered(app, tenant_headers, first["id"])
    done = await http_client.post(
        f"/api/v1/hypermesh/leases/{first['id']}/complete",
        headers=tenant_headers,
    )
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "ended"

    stop = await _pull_job(http_client, headers)
    assert stop["kind"] == "lease_stop"
    await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{stop['job_id']}/result",
        headers=headers,
        json={"passed": True},
    )
    after_stop = await http_client.get("/api/v1/hypermesh/agent/tunnel", headers=headers)
    assert after_stop.status_code == 200
    stopped = after_stop.json()
    assert stopped["status"] == "allocated"
    assert stopped["lease_id"] is None
    assert stopped["tunnel_id"] == first_peer["tunnel_id"]
    assert "peer_private_key" not in stopped
    assert stopped["server_public_key"] == first_peer["server_public_key"]
    assert stopped["client_address"] == first_peer["client_address"]
    assert stopped["endpoint"] == first_peer["endpoint"]

    second = await _offer_and_pay_p2(http_client, tenant_headers, uuid.uuid4())
    reused = await http_client.get("/api/v1/hypermesh/agent/tunnel", headers=headers)
    assert reused.status_code == 200
    ticket = reused.json()
    assert ticket["tunnel_id"] == first_peer["tunnel_id"]
    assert ticket["lease_id"] == second["id"]
    assert "peer_private_key" not in ticket
    assert ticket["client_address"] == first_peer["client_address"]
    assert ticket["endpoint"] == first_peer["endpoint"]
    assert ticket["server_public_key"] == first_peer["server_public_key"]

    start_two = await _pull_job(http_client, headers)
    assert start_two["kind"] == "lease_start"
    assert start_two["lease_id"] == second["id"]
    await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{start_two['job_id']}/result",
        headers=headers,
        json={"passed": True, "image_hash": LLAMA_8B_HASH},
    )
    no_new_ack = await http_client.get(
        f"/api/v1/hypermesh/leases/{second['id']}",
        headers=tenant_headers,
    )
    assert no_new_ack.json()["status"] == "active"


@pytest.mark.parametrize("expired", [False, True])
def test_detached_host_peer_survives_restart_and_late_stop(expired):
    """Clearing a ticket is durable and never clears a newer ticket."""
    session = MemoryPersistSession()
    store = new_seeded_store(session)
    lease_id = uuid.uuid4()
    original = allocate_tunnel(
        store, tenant_id=MARKETPLACE_TENANT_ID, lease_id=lease_id,
        device_id=FYBER_AGX_DEVICE_ID,
    )
    if expired:
        store.tunnels_for(MARKETPLACE_TENANT_ID)[original.id] = original.model_copy(
            update={"expires_at": datetime.now(UTC) - timedelta(hours=1)}
        )
    detach_lease_ticket(store, MARKETPLACE_TENANT_ID, lease_id)
    detach_lease_ticket(store, MARKETPLACE_TENANT_ID, lease_id)
    restored = HypermeshStore(session)
    idle = restored.tunnels_for(MARKETPLACE_TENANT_ID)[original.id]
    assert idle.lease_id is None
    assert idle.expires_at is None
    assert idle.status is TunnelStatus.ALLOCATED
    assert idle.server_private_key == original.server_private_key
    assert idle.client_address == original.client_address
    assert idle.to_agent_response().model_dump(mode="json")["lease_id"] is None
    assert idle.to_gateway_response().model_dump(mode="json")["lease_id"] is None

    next_lease = uuid.uuid4()
    reused = allocate_tunnel(
        restored, tenant_id=MARKETPLACE_TENANT_ID, lease_id=next_lease,
        device_id=FYBER_AGX_DEVICE_ID,
    )
    detach_lease_ticket(restored, MARKETPLACE_TENANT_ID, lease_id)
    assert restored.tunnels_for(MARKETPLACE_TENANT_ID)[reused.id].lease_id == next_lease
    assert reused.id == original.id
    assert reused.server_private_key == original.server_private_key
