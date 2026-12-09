"""POST /leases/{id}/usage: renter or internal only, conditional usage increment."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from host_fixture import FYBER_AGX_DEVICE_ID

from conftest import DEFAULT_RENTER_SUB, internal_settle_headers, tenant_session_headers
from hypermesh_service.domain.models import Lease, LeaseKind, LeaseStatus
from hypermesh_service.store import HypermeshStore


def _active_p2(tenant_id: uuid.UUID) -> Lease:
    return Lease(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        kind=LeaseKind.P2_LOADED_MODEL,
        status=LeaseStatus.ACTIVE,
        renter_user_id=uuid.UUID(DEFAULT_RENTER_SUB),
        class_id="",
        catalog_id="llama-3.1-8b-q4",
        device_id=FYBER_AGX_DEVICE_ID,
        reserved_hours=1,
        created_at=datetime.now(UTC),
        activated_at=datetime.now(UTC),
        billing_record_id=uuid.uuid4(),
        gross_cents=1200,
    )


def _url(lease: Lease) -> str:
    return f"/api/v1/hypermesh/leases/{lease.id}/usage"


@pytest.mark.asyncio
async def test_another_user_cannot_record_usage(http_client, app, tenant_a):
    store = app.state.hm_store
    lease = _active_p2(tenant_a)
    store.leases_for(tenant_a)[lease.id] = lease

    other = tenant_session_headers(tenant_a, sub=str(uuid.uuid4()))
    response = await http_client.post(_url(lease), headers=other, params={"tokens": 500})

    assert response.status_code == 403
    stored = HypermeshStore(store._persist).leases_for(tenant_a)[lease.id]
    assert stored.usage.token_count == 0


@pytest.mark.asyncio
async def test_owner_and_internal_caller_record_usage(http_client, app, tenant_a, tenant_headers):
    store = app.state.hm_store
    lease = _active_p2(tenant_a)
    store.leases_for(tenant_a)[lease.id] = lease

    owner = await http_client.post(
        _url(lease), headers=tenant_headers, params={"tokens": 1200, "loaded_hours": 1}
    )
    assert owner.status_code == 200, owner.text
    assert owner.json()["usage"] == {"token_count": 1200, "loaded_hours": 1}

    internal = await http_client.post(
        _url(lease), headers=internal_settle_headers(tenant_a), params={"tokens": 300}
    )
    assert internal.status_code == 200, internal.text
    assert internal.json()["usage"] == {"token_count": 1500, "loaded_hours": 1}
    stored = HypermeshStore(store._persist).leases_for(tenant_a)[lease.id]
    assert stored.usage.token_count == 1500
    assert stored.status is LeaseStatus.ACTIVE


@pytest.mark.asyncio
async def test_unknown_lease_stays_404(http_client, tenant_headers):
    response = await http_client.post(
        f"/api/v1/hypermesh/leases/{uuid.uuid4()}/usage", headers=tenant_headers
    )
    assert response.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "failed"),
    [(LeaseStatus.REFUNDED, False), (LeaseStatus.ENDED, False), (LeaseStatus.ACTIVE, True)],
)
async def test_stale_replica_usage_write_does_not_revive_a_moved_lease(
    http_client, app, tenant_a, status, failed
):
    store = app.state.hm_store
    lease = _active_p2(tenant_a)
    store.leases_for(tenant_a)[lease.id] = lease
    stale = HypermeshStore(store._persist)
    assert stale.leases_for(tenant_a)[lease.id].status is LeaseStatus.ACTIVE

    # Another replica closes, ends or fails the lease with a conditional update.
    stamp = datetime.now(UTC)
    assert store.claim_lease_transition(
        tenant_a,
        lease.id,
        expect_status=LeaseStatus.ACTIVE,
        status=None if failed else status,
        failed_at=stamp if failed else None,
    )

    # The stale replica still sees it active and records usage.
    assert stale.add_lease_usage(tenant_a, lease.id, tokens=900, loaded_hours=1) is None

    stored = HypermeshStore(store._persist).leases_for(tenant_a)[lease.id]
    assert stored.status is status
    assert stored.usage.token_count == 0
    assert (stored.failed_at == stamp) if failed else (stored.failed_at is None)


@pytest.mark.asyncio
async def test_usage_route_on_a_stale_replica_returns_409_after_a_close(
    http_client, app, tenant_a, tenant_headers
):
    store = app.state.hm_store
    lease = _active_p2(tenant_a)
    store.leases_for(tenant_a)[lease.id] = lease
    sibling = HypermeshStore(store._persist)
    assert sibling.claim_lease_transition(
        tenant_a, lease.id, expect_status=LeaseStatus.ACTIVE, status=LeaseStatus.REFUNDED
    )
    # The serving replica's in-memory copy is still the pre-close row.
    store.leases[tenant_a][lease.id] = lease

    response = await http_client.post(_url(lease), headers=tenant_headers, params={"tokens": 10})

    assert response.status_code == 409
    stored = HypermeshStore(store._persist).leases_for(tenant_a)[lease.id]
    assert stored.status is LeaseStatus.REFUNDED
    assert stored.usage.token_count == 0


@pytest.mark.asyncio
async def test_response_carries_the_stored_counters_not_the_cached_ones(
    http_client, app, tenant_a, tenant_headers
):
    store = app.state.hm_store
    lease = _active_p2(tenant_a)
    store.leases_for(tenant_a)[lease.id] = lease
    sibling = HypermeshStore(store._persist)
    assert sibling.add_lease_usage(tenant_a, lease.id, tokens=700, loaded_hours=2) is not None
    # This replica's copy still shows zero usage.
    assert store.leases[tenant_a][lease.id].usage.token_count == 0

    response = await http_client.post(_url(lease), headers=tenant_headers, params={"tokens": 5})

    assert response.status_code == 200, response.text
    assert response.json()["usage"] == {"token_count": 705, "loaded_hours": 2}


@pytest.mark.asyncio
async def test_a_database_error_on_the_usage_update_is_not_reported_as_success(
    http_client, app, tenant_a, monkeypatch
):
    store = app.state.hm_store
    lease = _active_p2(tenant_a)
    store.leases_for(tenant_a)[lease.id] = lease

    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(store._persist, "add_lease_usage", broken)
    with pytest.raises(RuntimeError, match="database unavailable"):
        store.add_lease_usage(tenant_a, lease.id, tokens=1, loaded_hours=0)
