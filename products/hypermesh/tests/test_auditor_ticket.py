from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException

from api.infrastructure.security.api_key_exchange_jwt import mint_api_key_session_jwt
from hypermesh_service.aiuditor_writer import ROLE_HEADER, WRITER_MISMATCH
from hypermesh_service.auditor_ticket import (
    AUDITOR_TICKET_AUTH_REQUIRED,
    AUDITOR_TICKET_EXISTS,
    AUDITOR_TICKET_RENTER_KEY,
    DEVICE_NOT_ENROLLED,
    DEVICE_ROLE_NOT_HOST,
    RENTER_LEASE_ON_DEVICE,
    issue_auditor_ticket,
)
from hypermesh_service.domain.models import PlaneRole, TicketPurpose
from hypermesh_service.events import LEASE_STARTED_V1, PAYOUT_DUE_V1
from hypermesh_service.leases import export_lease_audit
from hypermesh_service.seed import (FYBER_TEST_GATEWAY_ID, MARKETPLACE_TENANT_ID)
from hypermesh_service.store import new_seeded_store
from hypermesh_service.ticket import (
    TICKET_PURPOSE_IR,
    honor_ticket,
    require_ir_chat_purpose,
    require_renter_chat_purpose,
    TicketNotReady,
)
from conftest import (
    DEFAULT_RENTER_SUB,
    agent_headers,
    enroll_seed_secret,
    internal_settle_headers,
    tenant_session_headers,
)
from test_lease_renew import _plant_active
from test_lease_ticket import _gateway_headers, _offer_and_pay


def test_issue_auditor_ticket_is_ir_not_renter():
    store = new_seeded_store()
    start = datetime(2026, 9, 20, 16, 0, tzinfo=UTC)
    issued = issue_auditor_ticket(
        store,
        MARKETPLACE_TENANT_ID,
        FYBER_AGX_DEVICE_ID,
        reserved_hours=6,
        operator_user_id=uuid.UUID(DEFAULT_RENTER_SUB),
        now=start,
    )
    assert issued.purpose is TicketPurpose.IR
    assert issued.device_id == FYBER_AGX_DEVICE_ID
    assert issued.exp == start + timedelta(hours=6)
    lease = store.leases_for(MARKETPLACE_TENANT_ID)[issued.lease_id]
    assert lease.purpose is TicketPurpose.IR
    assert lease.status.value == "active"
    assert lease.billing_record_id is None
    assert lease.payment_amount_atoms is None
    assert lease.payment_test_credit_available is False
    honored = honor_ticket(issued.ticket, gateway_id=FYBER_TEST_GATEWAY_ID, now=start)
    assert honored.purpose == TICKET_PURPOSE_IR
    assert honored.tenant_id == MARKETPLACE_TENANT_ID
    assert lease.contract_id is not None
    assert honored.contract_id == lease.contract_id
    require_ir_chat_purpose(honored)
    with pytest.raises(TicketNotReady):
        require_renter_chat_purpose(honored)
    reasons = [
        row["reason"]
        for row in export_lease_audit(store, MARKETPLACE_TENANT_ID, issued.lease_id)
    ]
    assert "auditor_ticket" in reasons


def test_issue_auditor_ticket_refuses_live_renter_lease():
    store = new_seeded_store()
    _plant_active(store)
    with pytest.raises(HTTPException) as exc:
        issue_auditor_ticket(
            store,
            MARKETPLACE_TENANT_ID,
            FYBER_AGX_DEVICE_ID,
            reserved_hours=1,
            operator_user_id=uuid.UUID(DEFAULT_RENTER_SUB),
        )
    assert exc.value.status_code == 409
    assert exc.value.detail == RENTER_LEASE_ON_DEVICE


def test_issue_auditor_ticket_refuses_second_ir_on_same_host():
    store = new_seeded_store()
    issue_auditor_ticket(
        store,
        MARKETPLACE_TENANT_ID,
        FYBER_AGX_DEVICE_ID,
        reserved_hours=1,
        operator_user_id=uuid.UUID(DEFAULT_RENTER_SUB),
    )
    with pytest.raises(HTTPException) as exc:
        issue_auditor_ticket(
            store,
            MARKETPLACE_TENANT_ID,
            FYBER_AGX_DEVICE_ID,
            reserved_hours=1,
            operator_user_id=uuid.UUID(DEFAULT_RENTER_SUB),
        )
    assert exc.value.status_code == 409
    assert exc.value.detail == AUDITOR_TICKET_EXISTS


@pytest.mark.asyncio
async def test_auditor_ticket_http_mint_and_gateway_pull(
    http_client, tenant_headers, event_sink
):
    refused = await http_client.post(
        "/api/v1/hypermesh/auditor-tickets",
        headers={**tenant_headers, ROLE_HEADER: "witness"},
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "reserved_hours": 2},
    )
    assert refused.status_code == 403
    assert refused.json()["detail"] == WRITER_MISMATCH
    minted = await http_client.post(
        "/api/v1/hypermesh/auditor-tickets",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "reserved_hours": 2},
    )
    assert minted.status_code == 201, minted.text
    body = minted.json()
    assert body["purpose"] == "ir"
    assert body["device_id"] == str(FYBER_AGX_DEVICE_ID)
    assert body["ticket"].startswith("hm1.")
    assert body["lease_id"]
    dumped = str(event_sink)
    assert LEASE_STARTED_V1 not in [e["event_type"] for e in event_sink]
    assert PAYOUT_DUE_V1 not in [e["event_type"] for e in event_sink]
    assert body["ticket"] not in dumped
    assert "test-plane-hypermesh-ticket-hmac" not in dumped

    gateway_headers, gateway_secret = await _gateway_headers(http_client, tenant_headers)
    pulled = await http_client.get(
        "/api/v1/hypermesh/gateway/tickets",
        headers=gateway_headers,
    )
    assert pulled.status_code == 200, pulled.text
    rows = pulled.json()["tickets"]
    assert len(rows) == 1
    assert rows[0]["lease_id"] == body["lease_id"]
    assert rows[0]["purpose"] == "ir"
    honored = honor_ticket(rows[0]["ticket"], gateway_id=FYBER_TEST_GATEWAY_ID)
    require_ir_chat_purpose(honored)
    assert gateway_secret not in rows[0]["ticket"]


@pytest.mark.asyncio
async def test_auditor_ticket_accepts_ir_exchange_and_internal(
    http_client, tenant_headers
):
    ir_token = mint_api_key_session_jwt(
        key_record_id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        scopes=[],
        purpose="ir",
    )
    minted = await http_client.post(
        "/api/v1/hypermesh/auditor-tickets",
        headers={**tenant_headers, "Authorization": f"Bearer {ir_token}"},
        json={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert minted.status_code == 201, minted.text

    again = await http_client.post(
        "/api/v1/hypermesh/auditor-tickets",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert again.status_code == 409
    assert again.json()["detail"] == AUDITOR_TICKET_EXISTS


@pytest.mark.asyncio
async def test_auditor_ticket_refuses_renter_key_and_machines(
    http_client, tenant_headers
):
    renter_token = mint_api_key_session_jwt(
        key_record_id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        scopes=[],
        purpose="renter",
    )
    denied = await http_client.post(
        "/api/v1/hypermesh/auditor-tickets",
        headers={**tenant_headers, "Authorization": f"Bearer {renter_token}"},
        json={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert denied.status_code == 401
    assert denied.json()["detail"] == AUDITOR_TICKET_RENTER_KEY

    header_only = await http_client.post(
        "/api/v1/hypermesh/auditor-tickets",
        headers={"X-Tenant-ID": str(MARKETPLACE_TENANT_ID)},
        json={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert header_only.status_code == 401

    secret = await enroll_seed_secret(http_client, tenant_headers)
    machine = await http_client.post(
        "/api/v1/hypermesh/auditor-tickets",
        headers=agent_headers(tenant_headers, secret),
        json={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert machine.status_code == 401
    assert machine.json()["detail"] == AUDITOR_TICKET_AUTH_REQUIRED


@pytest.mark.asyncio
async def test_auditor_ticket_refuses_foreign_tenant(http_client, tenant_headers):
    foreign = tenant_session_headers(uuid.UUID("11111111-2222-3333-4444-555555555555"))
    denied = await http_client.post(
        "/api/v1/hypermesh/auditor-tickets",
        headers=foreign,
        json={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert denied.status_code == 404


@pytest.mark.asyncio
async def test_auditor_ticket_refuses_starting_renter_lease(
    http_client, tenant_headers
):
    await _offer_and_pay(http_client, tenant_headers, renter=uuid.UUID(DEFAULT_RENTER_SUB))
    denied = await http_client.post(
        "/api/v1/hypermesh/auditor-tickets",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert denied.status_code == 409
    assert denied.json()["detail"] == RENTER_LEASE_ON_DEVICE


@pytest.mark.asyncio
async def test_auditor_ticket_refuses_unenrolled_and_non_host(
    app, http_client, tenant_headers
):
    store = app.state.hm_store
    host = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID] = host.model_copy(
        update={"enrolled": False}
    )
    unenrolled = await http_client.post(
        "/api/v1/hypermesh/auditor-tickets",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert unenrolled.status_code == 409
    assert unenrolled.json()["detail"] == DEVICE_NOT_ENROLLED

    store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID] = host.model_copy(
        update={"enrolled": True, "role": PlaneRole.GATEWAY}
    )
    gateway = await http_client.post(
        "/api/v1/hypermesh/auditor-tickets",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert gateway.status_code == 409
    assert gateway.json()["detail"] == DEVICE_ROLE_NOT_HOST

    missing = await http_client.post(
        "/api/v1/hypermesh/auditor-tickets",
        headers=tenant_headers,
        json={"device_id": str(uuid.uuid4())},
    )
    assert missing.status_code == 404
