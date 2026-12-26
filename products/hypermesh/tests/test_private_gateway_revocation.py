"""Gateway pulls observe model revocations committed on another replica."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from hypermesh_service.domain.models import IssuedTicket
from hypermesh_service.interfaces.api import routes
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.store import HypermeshStore


@pytest.mark.parametrize("operations_enabled", [False, True])
async def test_hydrated_gateway_cache_drops_revoked_grant(
    monkeypatch, operations_enabled
):
    tenant, lease, gateway, device = (uuid.uuid4() for _ in range(4))
    persist = MemoryPersistSession()
    store = HypermeshStore(persist=persist)
    ticket = IssuedTicket(
        lease_id=lease,
        device_id=device,
        assigned_gateway_id=gateway,
        client_address="10.0.0.2",
        exp=datetime.now(UTC) + timedelta(minutes=10),
        ticket="signed",
    )
    store.tickets_for(tenant)[lease] = ticket
    # Direct SQL lifecycle closure on another replica bypasses this store cache.
    persist.delete("tickets", tenant, lease)
    persist.upsert("revoked_tickets", tenant, lease, {"lease_id": str(lease)})
    assert lease in store.tickets_for(tenant)
    if operations_enabled:
        monkeypatch.setenv("HYPERMESH_MODEL_OPERATIONS_ENABLED", "1")
    else:
        monkeypatch.delenv("HYPERMESH_MODEL_OPERATIONS_ENABLED", raising=False)
    monkeypatch.setattr(routes, "_store", lambda request: store)
    monkeypatch.setattr(
        routes,
        "_require_gateway_auth",
        lambda request, store: SimpleNamespace(tenant_id=tenant, id=gateway),
    )
    monkeypatch.setattr(routes, "revoke_expired_tunnels", lambda *args: None)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(hm_persist=persist)))
    result = await routes.gateway_list_tickets(request)
    assert not result.tickets
    assert lease in result.revoked_lease_ids
