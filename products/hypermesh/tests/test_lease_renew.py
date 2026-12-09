from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException

from hypermesh_service.domain.models import (
    JobKind,
    Lease,
    LeaseKind,
    LeaseStatus,
    TunnelStatus,
)
from hypermesh_service.leases import (
    LEASE_RENEW_NO_TICKET,
    LEASE_RENEW_NO_TUNNEL,
    LEASE_RENEW_NOT_ACTIVE,
    LEASE_RENEW_PAID,
    LEASE_RENEW_REVOKED,
    expire_due_tickets,
    export_lease_audit,
    renew_lease,
)
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.store import HypermeshStore, new_seeded_store
from hypermesh_service.tunnels import allocate_tunnel
from conftest import (
    DEFAULT_RENTER_SUB,
    agent_headers,
    enroll_seed_secret,
    tenant_session_headers,
)
from test_lease_ticket import _activate, _gateway_headers, _offer_and_pay


def _plant_active(
    store,
    *,
    reserved_hours: int = 1,
    now: datetime | None = None,
    renter_user_id: uuid.UUID | None = None,
) -> Lease:
    clock = now if now is not None else datetime.now(UTC)
    lease_id = uuid.uuid4()
    tunnel = allocate_tunnel(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        lease_id=lease_id,
        device_id=FYBER_AGX_DEVICE_ID,
    )
    lease = Lease(
        id=lease_id,
        tenant_id=MARKETPLACE_TENANT_ID,
        kind=LeaseKind.P2_LOADED_MODEL,
        status=LeaseStatus.ACTIVE,
        renter_user_id=renter_user_id or uuid.UUID(DEFAULT_RENTER_SUB),
        class_id="agx-large",
        catalog_id=CATALOG_LLAMA_8B,
        device_id=FYBER_AGX_DEVICE_ID,
        reserved_hours=reserved_hours,
        created_at=clock,
        activated_at=clock,
        contract_id=uuid.uuid4(),
        contract_until=clock + timedelta(days=60),
    )
    store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = lease
    from hypermesh_service.leases import _issue_active_ticket

    issued = _issue_active_ticket(store, lease, tunnel, now=clock)
    assert issued is not None
    return lease


def test_renew_extends_reserved_hours_and_keeps_peer():
    store = new_seeded_store()
    start = datetime(2026, 9, 20, 12, 0, tzinfo=UTC)
    lease = _plant_active(store, reserved_hours=1, now=start)
    tunnel = store.tunnel_for_lease(MARKETPLACE_TENANT_ID, lease.id)
    assert tunnel is not None
    peer = tunnel.peer_private_key
    before = store.tickets_for(MARKETPLACE_TENANT_ID)[lease.id]

    renewed = renew_lease(
        store,
        MARKETPLACE_TENANT_ID,
        lease.id,
        reserved_hours=2,
        now=start + timedelta(minutes=10),
    )
    assert renewed.reserved_hours == 3
    assert renewed.status is LeaseStatus.ACTIVE
    after = store.tickets_for(MARKETPLACE_TENANT_ID)[lease.id]
    assert after.exp == start + timedelta(minutes=10, hours=3)
    assert after.ticket != before.ticket
    kept = store.tunnel_for_lease(MARKETPLACE_TENANT_ID, lease.id)
    assert kept is not None
    assert kept.status is TunnelStatus.ALLOCATED
    assert kept.peer_private_key == peer
    stops = [
        job
        for job in store.jobs_for(MARKETPLACE_TENANT_ID).values()
        if job.kind is JobKind.LEASE_STOP and job.lease_id == lease.id
    ]
    assert stops == []
    reasons = [row["reason"] for row in export_lease_audit(store, MARKETPLACE_TENANT_ID, lease.id)]
    assert "renewed" in reasons
    assert "prompt" not in str(export_lease_audit(store, MARKETPLACE_TENANT_ID, lease.id))


def test_renew_holds_ticket_past_old_exp_then_expire_at_new_window():
    store = new_seeded_store()
    start = datetime(2026, 9, 20, 12, 0, tzinfo=UTC)
    lease = _plant_active(store, reserved_hours=1, now=start)
    renew_lease(
        store,
        MARKETPLACE_TENANT_ID,
        lease.id,
        reserved_hours=1,
        now=start + timedelta(minutes=5),
    )
    old_exp = start + timedelta(hours=1)
    assert expire_due_tickets(store, MARKETPLACE_TENANT_ID, now=old_exp) == []
    assert lease.id in store.tickets_for(MARKETPLACE_TENANT_ID)
    new_exp = start + timedelta(minutes=5, hours=2)
    dropped = expire_due_tickets(store, MARKETPLACE_TENANT_ID, now=new_exp)
    assert dropped == [lease.id]
    assert lease.id not in store.tickets_for(MARKETPLACE_TENANT_ID)
    assert lease.id in store.revoked_tickets_for(MARKETPLACE_TENANT_ID)


def test_renew_refuses_offered_revoked_and_missing_ticket():
    store = new_seeded_store()
    offered = Lease(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        kind=LeaseKind.P2_LOADED_MODEL,
        status=LeaseStatus.OFFERED,
        renter_user_id=uuid.UUID(DEFAULT_RENTER_SUB),
        class_id="agx-large",
        catalog_id=CATALOG_LLAMA_8B,
        reserved_hours=1,
        created_at=datetime.now(UTC),
    )
    store.leases_for(MARKETPLACE_TENANT_ID)[offered.id] = offered
    with pytest.raises(HTTPException) as offered_err:
        renew_lease(store, MARKETPLACE_TENANT_ID, offered.id, reserved_hours=1)
    assert offered_err.value.status_code == 409
    assert offered_err.value.detail == LEASE_RENEW_NOT_ACTIVE

    lease = _plant_active(store)
    store.revoked_tickets_for(MARKETPLACE_TENANT_ID).add(lease.id)
    with pytest.raises(HTTPException) as revoked_err:
        renew_lease(store, MARKETPLACE_TENANT_ID, lease.id, reserved_hours=1)
    assert revoked_err.value.status_code == 409
    assert revoked_err.value.detail == LEASE_RENEW_REVOKED

    live = _plant_active(store)
    del store.tickets_for(MARKETPLACE_TENANT_ID)[live.id]
    with pytest.raises(HTTPException) as missing_err:
        renew_lease(store, MARKETPLACE_TENANT_ID, live.id, reserved_hours=1)
    assert missing_err.value.status_code == 409
    assert missing_err.value.detail == LEASE_RENEW_NO_TICKET


def test_renew_refuses_missing_lease_and_missing_tunnel():
    store = new_seeded_store()
    with pytest.raises(HTTPException) as missing:
        renew_lease(store, MARKETPLACE_TENANT_ID, uuid.uuid4(), reserved_hours=1)
    assert missing.value.status_code == 404

    lease = _plant_active(store)
    tunnel = store.tunnel_for_lease(MARKETPLACE_TENANT_ID, lease.id)
    assert tunnel is not None
    del store.tunnels_for(MARKETPLACE_TENANT_ID)[tunnel.id]
    with pytest.raises(HTTPException) as no_tunnel:
        renew_lease(store, MARKETPLACE_TENANT_ID, lease.id, reserved_hours=1)
    assert no_tunnel.value.status_code == 409
    assert no_tunnel.value.detail == LEASE_RENEW_NO_TUNNEL

    orphan = _plant_active(store)
    store.leases_for(MARKETPLACE_TENANT_ID)[orphan.id] = orphan.model_copy(
        update={"device_id": None}
    )
    with pytest.raises(HTTPException) as no_device:
        renew_lease(store, MARKETPLACE_TENANT_ID, orphan.id, reserved_hours=1)
    assert no_device.value.status_code == 409
    assert no_device.value.detail == LEASE_RENEW_NO_TUNNEL


def test_renew_accepts_naive_now_and_defaults_clock():
    store = new_seeded_store()
    naive = datetime(2026, 9, 20, 12, 0)
    lease = _plant_active(store, reserved_hours=1, now=naive.replace(tzinfo=UTC))
    renewed = renew_lease(
        store, MARKETPLACE_TENANT_ID, lease.id, reserved_hours=1, now=naive
    )
    assert renewed.reserved_hours == 2
    exp = store.tickets_for(MARKETPLACE_TENANT_ID)[lease.id].exp
    assert exp.tzinfo is not None
    live = _plant_active(store, reserved_hours=1)
    again = renew_lease(store, MARKETPLACE_TENANT_ID, live.id, reserved_hours=1)
    assert again.reserved_hours == 2


def test_renew_caps_reserved_hours_at_thirty_days():
    store = new_seeded_store()
    start = datetime(2026, 9, 20, 12, 0, tzinfo=UTC)
    lease = _plant_active(store, reserved_hours=24 * 30, now=start)
    renewed = renew_lease(
        store, MARKETPLACE_TENANT_ID, lease.id, reserved_hours=8, now=start
    )
    assert renewed.reserved_hours == 24 * 30
    assert store.tickets_for(MARKETPLACE_TENANT_ID)[lease.id].exp == start + timedelta(
        hours=24 * 30
    )


def test_renew_persists_reserved_hours_and_new_ticket():
    session = MemoryPersistSession()
    first = new_seeded_store(session)
    start = datetime(2026, 9, 20, 12, 0, tzinfo=UTC)
    lease = _plant_active(first, reserved_hours=1, now=start)
    renew_lease(first, MARKETPLACE_TENANT_ID, lease.id, reserved_hours=3, now=start)
    second = HypermeshStore(session)
    restored = second.leases_for(MARKETPLACE_TENANT_ID)[lease.id]
    assert restored.reserved_hours == 4
    ticket = second.tickets_for(MARKETPLACE_TENANT_ID)[lease.id]
    assert ticket.exp == start + timedelta(hours=4)
    assert ticket.ticket.startswith("hm1.")


def test_renew_refuses_a_paid_lease():
    """A paid lease keeps the window its payment priced. No free extra hours."""

    store = new_seeded_store()
    start = datetime(2026, 9, 20, 12, 0, tzinfo=UTC)
    for paid in (
        {"billing_record_id": uuid.uuid4()},
        {"gross_cents": 1200},
    ):
        lease = _plant_active(store, reserved_hours=1, now=start)
        store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = lease.model_copy(update=paid)
        before = store.tickets_for(MARKETPLACE_TENANT_ID)[lease.id]
        with pytest.raises(HTTPException) as err:
            renew_lease(
                store, MARKETPLACE_TENANT_ID, lease.id, reserved_hours=8, now=start
            )
        assert err.value.status_code == 409
        assert err.value.detail == LEASE_RENEW_PAID
        assert store.leases_for(MARKETPLACE_TENANT_ID)[lease.id].reserved_hours == 1
        assert store.tickets_for(MARKETPLACE_TENANT_ID)[lease.id] == before


@pytest.mark.asyncio
async def test_renew_http_refuses_a_paid_lease_and_keeps_its_ticket(
    http_client, tenant_headers, event_sink
):
    renter = uuid.uuid4()
    lease = await _offer_and_pay(http_client, tenant_headers, renter=renter)
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    await _activate(http_client, tenant_headers, lease["id"], headers)
    gateway_headers, _ = await _gateway_headers(http_client, tenant_headers)
    before = await http_client.get(
        "/api/v1/hypermesh/gateway/tickets",
        headers=gateway_headers,
    )
    assert before.status_code == 200, before.text
    first_ticket = before.json()["tickets"][0]["ticket"]

    renewed = await http_client.post(
        f"/api/v1/hypermesh/leases/{lease['id']}/renew",
        headers=tenant_headers,
        json={"reserved_hours": 2},
    )
    assert renewed.status_code == 409, renewed.text
    assert renewed.json()["detail"] == LEASE_RENEW_PAID
    after = await http_client.get(
        "/api/v1/hypermesh/gateway/tickets",
        headers=gateway_headers,
    )
    assert after.status_code == 200
    row = after.json()["tickets"][0]
    assert row["lease_id"] == lease["id"]
    assert row["ticket"] == first_ticket
    detail = await http_client.get(
        f"/api/v1/hypermesh/leases/{lease['id']}",
        headers=tenant_headers,
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["reserved_hours"] == 1
    audit = await http_client.get(
        f"/api/v1/hypermesh/leases/{lease['id']}/audit",
        headers=tenant_headers,
    )
    assert audit.status_code == 200
    reasons = [row["reason"] for row in audit.json()["events"]]
    assert "renewed" not in reasons
    assert "hypermesh.lease.ended.v1" not in [e["event_type"] for e in event_sink]


@pytest.mark.asyncio
async def test_renew_http_refuses_machine_and_header_only(
    http_client, tenant_headers
):
    renter = uuid.uuid4()
    lease = await _offer_and_pay(http_client, tenant_headers, renter=renter)
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    await _activate(http_client, tenant_headers, lease["id"], headers)

    machine = await http_client.post(
        f"/api/v1/hypermesh/leases/{lease['id']}/renew",
        headers=agent_headers(tenant_headers, secret),
        json={"reserved_hours": 1},
    )
    assert machine.status_code in {401, 403}, machine.text

    header_only = await http_client.post(
        f"/api/v1/hypermesh/leases/{lease['id']}/renew",
        headers={"X-Tenant-ID": str(MARKETPLACE_TENANT_ID)},
        json={"reserved_hours": 1},
    )
    assert header_only.status_code == 401, header_only.text

    foreign = await http_client.post(
        f"/api/v1/hypermesh/leases/{lease['id']}/renew",
        headers=tenant_session_headers(MARKETPLACE_TENANT_ID, sub=str(uuid.uuid4())),
        json={"reserved_hours": 1},
    )
    assert foreign.status_code == 403, foreign.text

    missing = await http_client.post(
        f"/api/v1/hypermesh/leases/{uuid.uuid4()}/renew",
        headers=tenant_headers,
        json={"reserved_hours": 1},
    )
    assert missing.status_code == 404, missing.text


@pytest.mark.parametrize('elapsed', [timedelta(minutes=5), timedelta(hours=2)])
def test_real_ir_renewal_refuses_without_reauthorization_and_preserves_state(elapsed):
    from hypermesh_service.auditor_ticket import issue_auditor_ticket
    start = datetime(2026, 9, 20, 12, tzinfo=UTC)
    store = new_seeded_store()
    ticket = issue_auditor_ticket(store, MARKETPLACE_TENANT_ID, FYBER_AGX_DEVICE_ID,
        reserved_hours=1, operator_user_id=uuid.UUID(DEFAULT_RENTER_SUB), now=start)
    lease = store.leases_for(MARKETPLACE_TENANT_ID)[ticket.lease_id]
    before = lease.model_dump()
    audit = list(export_lease_audit(store, MARKETPLACE_TENANT_ID, lease.id))
    with pytest.raises(HTTPException) as refused:
        renew_lease(store, MARKETPLACE_TENANT_ID, lease.id, reserved_hours=1, now=start+elapsed)
    assert refused.value.status_code == 409
    assert store.leases_for(MARKETPLACE_TENANT_ID)[lease.id].model_dump() == before
    assert store.tickets_for(MARKETPLACE_TENANT_ID)[lease.id] == ticket
    assert export_lease_audit(store, MARKETPLACE_TENANT_ID, lease.id) == audit
