from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID
"""Renter host-ticket presence hides the blob and the host address."""


import uuid
from datetime import UTC, datetime, timedelta

import pytest

from hypermesh_service.domain.models import HostTicketPresence, IssuedTicket, TicketPurpose
from hypermesh_service.host_tickets import present_host_tickets
from hypermesh_service.seed import (FYBER_TEST_GATEWAY_ID)


def _issued(lease_id: uuid.UUID, ticket: str, device_id: uuid.UUID = FYBER_AGX_DEVICE_ID) -> IssuedTicket:
    return IssuedTicket(
        lease_id=lease_id,
        device_id=device_id,
        assigned_gateway_id=FYBER_TEST_GATEWAY_ID,
        client_address="10.77.0.2/32",
        status="active",
        exp=datetime.now(UTC) + timedelta(hours=1),
        ticket=ticket,
        purpose=TicketPurpose.RENTER,
    )


def test_present_host_tickets_drops_revoked_and_blank():
    live = uuid.uuid4()
    revoked = uuid.uuid4()
    blank = uuid.uuid4()
    rows = present_host_tickets(
        [
            _issued(revoked, "hm1.revoked"),
            _issued(blank, "  "),
            _issued(live, "hm1.live"),
        ],
        [revoked],
    )
    assert rows == [
        HostTicketPresence(lease_id=live, device_id=FYBER_AGX_DEVICE_ID, ticket_present=True)
    ]


@pytest.mark.asyncio
async def test_renter_host_tickets_hide_the_blob(http_client, app, tenant_headers, tenant_a):
    live = uuid.uuid4()
    revoked = uuid.uuid4()
    store = app.state.hm_store
    store.tickets_for(tenant_a)[live] = _issued(live, "hm1.secret-ticket")
    store.tickets_for(tenant_a)[revoked] = _issued(revoked, "hm1.other-ticket")
    store.revoked_tickets_for(tenant_a).add(revoked)

    response = await http_client.get(
        "/api/v1/hypermesh/renter/host-tickets",
        headers=tenant_headers,
    )
    assert response.status_code == 200, response.text
    hosts = response.json()["hosts"]
    assert hosts == [
        {
            "lease_id": str(live),
            "device_id": str(FYBER_AGX_DEVICE_ID),
            "ticket_present": True,
        }
    ]
    assert "hm1." not in response.text
    assert "10.77" not in response.text
    assert "client_address" not in response.text
