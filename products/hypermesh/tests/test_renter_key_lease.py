"""purpose=renter exchange keys create, list, show, and complete in their tenant."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from host_fixture import FYBER_AGX_DEVICE_ID

from api.infrastructure.persistence.tenant_membership import MARKETPLACE_TENANT_ID
from api.infrastructure.security.api_key_exchange_jwt import mint_api_key_session_jwt
from conftest import DEFAULT_RENTER_SUB
from hypermesh_service.domain.models import (
    Lease,
    LeaseKind,
    LeaseStatus,
    LoadedInstanceState,
    PathBState,
    PlaneRole,
    SellState,
)
from hypermesh_service.lease_auth import (
    LEASE_CREATE_AUTH_REQUIRED,
    LEASE_CREATE_PURPOSE_REQUIRED,
    LEASE_CREATE_RENTER_MISMATCH,
    LEASE_CREATE_RENTER_UNBOUND,
    LEASE_CREATE_TENANT_MISMATCH,
)
from hypermesh_service.seed import CATALOG_LLAMA_8B
from hypermesh_service.service_user_map import bind_service_user, clear_service_user_map
from hypermesh_service.tenant import TENANT_MISMATCH

OTHER_RENTER = uuid.UUID("33333333-3333-3333-3333-333333333333")


@pytest.fixture(autouse=True)
def _clear_key_bindings():
    clear_service_user_map()
    yield
    clear_service_user_map()


def _ready_agx(app) -> None:
    store = app.state.hm_store
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device.model_copy(
        update={
            "sell_state": SellState.SELLING,
            "last_heartbeat_at": datetime.now(UTC),
            "role": PlaneRole.HOST,
            "loaded_catalog_id": CATALOG_LLAMA_8B,
            "loaded_instance_state": LoadedInstanceState.GREEN,
            "path_b_state": PathBState.GREEN,
            "enrolled": True,
        }
    )


def _lease_body(renter: str | None = DEFAULT_RENTER_SUB) -> dict[str, object]:
    body: dict[str, object] = {"request_id": str(uuid.uuid4()),
        "kind": "p2_loaded_model",
        "catalog_id": CATALOG_LLAMA_8B,
        "device_id": str(FYBER_AGX_DEVICE_ID),
        "reserved_hours": 1,
        "purpose": "renter",
    }
    if renter is not None:
        body["renter_user_id"] = renter
    return body


def _exchange_headers(
    tenant_id: uuid.UUID, *, purpose: str, key_id: uuid.UUID | None = None
) -> dict[str, str]:
    token = mint_api_key_session_jwt(
        key_record_id=key_id or uuid.uuid4(),
        tenant_id=tenant_id,
        scopes=[],
        purpose=purpose,
    )
    return {
        "X-Tenant-ID": str(tenant_id),
        "Authorization": f"Bearer {token}",
    }


def _store_lease(
    app,
    tenant_id: uuid.UUID,
    *,
    renter_user_id: uuid.UUID,
    status: LeaseStatus = LeaseStatus.ACTIVE,
    activated_at: datetime | None = None,
) -> Lease:
    lease_id = uuid.uuid4()
    lease = Lease(
        id=lease_id,
        tenant_id=tenant_id,
        kind=LeaseKind.P2_LOADED_MODEL,
        status=status,
        renter_user_id=renter_user_id,
        class_id="agx-large",
        catalog_id=CATALOG_LLAMA_8B,
        device_id=FYBER_AGX_DEVICE_ID,
        reserved_hours=1,
        created_at=datetime.now(UTC) - timedelta(hours=3),
        activated_at=activated_at,
    )
    app.state.hm_store.leases_for(tenant_id)[lease_id] = lease
    return lease


@pytest.mark.asyncio
async def test_renter_key_creates_lists_shows_and_completes_own_tenant(
    app, http_client, payment_client
):
    _ready_agx(app)
    headers = _exchange_headers(MARKETPLACE_TENANT_ID, purpose="renter")
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=headers,
        json=_lease_body(),
    )
    assert created.status_code == 201, created.text
    lease_id = created.json()["id"]
    assert created.json()["renter_user_id"] == DEFAULT_RENTER_SUB
    assert created.json()["tenant_id"] == str(MARKETPLACE_TENANT_ID)
    assert payment_client.calls[-1]["authorization"] == headers["Authorization"]

    listed = await http_client.get("/api/v1/hypermesh/leases", headers=headers)
    assert listed.status_code == 200, listed.text
    assert lease_id in {row["id"] for row in listed.json()}

    shown = await http_client.get(
        f"/api/v1/hypermesh/leases/{lease_id}", headers=headers
    )
    assert shown.status_code == 200, shown.text
    assert shown.json()["id"] == lease_id

    ended = _store_lease(
        app,
        MARKETPLACE_TENANT_ID,
        renter_user_id=uuid.UUID(DEFAULT_RENTER_SUB),
        activated_at=datetime.now(UTC) - timedelta(hours=2),
    )
    completed = await http_client.post(
        f"/api/v1/hypermesh/leases/{ended.id}/complete",
        headers=headers,
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["status"] == "ended"


@pytest.mark.asyncio
async def test_service_key_still_creates_and_ir_key_does_not(
    app, http_client, payment_client, tenant_headers
):
    _ready_agx(app)
    key_id = uuid.uuid4()
    bind_service_user(key_id, uuid.UUID(DEFAULT_RENTER_SUB))
    headers = _exchange_headers(
        MARKETPLACE_TENANT_ID, purpose="service", key_id=key_id
    )
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=headers,
        json=_lease_body(),
    )
    assert created.status_code == 201, created.text

    denied = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=_exchange_headers(MARKETPLACE_TENANT_ID, purpose="ir"),
        json=_lease_body(),
    )
    assert denied.status_code == 401
    assert denied.json()["detail"] == LEASE_CREATE_PURPOSE_REQUIRED
    assert payment_client.calls[-1]["authorization"] == headers["Authorization"]


@pytest.mark.asyncio
async def test_renter_key_uses_body_user_and_binding_wins(app, http_client):
    _ready_agx(app)
    missing = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=_exchange_headers(MARKETPLACE_TENANT_ID, purpose="renter"),
        json=_lease_body(renter=None),
    )
    assert missing.status_code == 400
    assert missing.json()["detail"] == LEASE_CREATE_RENTER_UNBOUND

    key_id = uuid.uuid4()
    bind_service_user(key_id, uuid.UUID(DEFAULT_RENTER_SUB))
    headers = _exchange_headers(
        MARKETPLACE_TENANT_ID, purpose="renter", key_id=key_id
    )
    mismatch = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=headers,
        json=_lease_body(str(OTHER_RENTER)),
    )
    assert mismatch.status_code == 403
    assert mismatch.json()["detail"] == LEASE_CREATE_RENTER_MISMATCH

    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=headers,
        json=_lease_body(),
    )
    assert created.status_code == 201, created.text
    assert created.json()["renter_user_id"] == DEFAULT_RENTER_SUB


@pytest.mark.asyncio
async def test_bound_renter_key_cannot_read_or_complete_another_users_lease(
    app, http_client
):
    _ready_agx(app)
    key_id = uuid.uuid4()
    bind_service_user(key_id, uuid.UUID(DEFAULT_RENTER_SUB))
    headers = _exchange_headers(
        MARKETPLACE_TENANT_ID, purpose="renter", key_id=key_id
    )
    foreign = _store_lease(
        app,
        MARKETPLACE_TENANT_ID,
        renter_user_id=OTHER_RENTER,
        activated_at=datetime.now(UTC) - timedelta(hours=2),
    )
    listed = await http_client.get("/api/v1/hypermesh/leases", headers=headers)
    assert listed.status_code == 200
    assert str(foreign.id) not in {row["id"] for row in listed.json()}

    shown = await http_client.get(
        f"/api/v1/hypermesh/leases/{foreign.id}", headers=headers
    )
    assert shown.status_code == 404

    completed = await http_client.post(
        f"/api/v1/hypermesh/leases/{foreign.id}/complete",
        headers=headers,
    )
    assert completed.status_code == 403
    assert (
        app.state.hm_store.leases_for(MARKETPLACE_TENANT_ID)[foreign.id].status
        is LeaseStatus.ACTIVE
    )


@pytest.mark.asyncio
async def test_renter_key_cannot_read_or_complete_another_tenants_lease(
    app, http_client, tenant_b
):
    _ready_agx(app)
    headers = _exchange_headers(MARKETPLACE_TENANT_ID, purpose="renter")
    foreign = _store_lease(
        app,
        tenant_b,
        renter_user_id=uuid.UUID(DEFAULT_RENTER_SUB),
        activated_at=datetime.now(UTC) - timedelta(hours=2),
    )

    hidden = await http_client.get(
        f"/api/v1/hypermesh/leases/{foreign.id}", headers=headers
    )
    assert hidden.status_code == 404

    listed = await http_client.get("/api/v1/hypermesh/leases", headers=headers)
    assert listed.status_code == 200
    assert str(foreign.id) not in {row["id"] for row in listed.json()}

    stayed = await http_client.post(
        f"/api/v1/hypermesh/leases/{foreign.id}/complete",
        headers=headers,
    )
    assert stayed.status_code == 404
    assert app.state.hm_store.leases_for(tenant_b)[foreign.id].status is LeaseStatus.ACTIVE

    spoofed = {**headers, "X-Tenant-ID": str(tenant_b)}
    for method, path in (
        ("get", f"/api/v1/hypermesh/leases/{foreign.id}"),
        ("get", "/api/v1/hypermesh/leases"),
        ("post", f"/api/v1/hypermesh/leases/{foreign.id}/complete"),
        ("post", "/api/v1/hypermesh/leases"),
    ):
        response = await getattr(http_client, method)(
            path,
            headers=spoofed,
            **({"json": _lease_body()} if method == "post" and path.endswith("/leases") else {}),
        )
        assert response.status_code == 403, (method, path, response.text)
        assert response.json()["detail"] in {
            LEASE_CREATE_TENANT_MISMATCH,
            TENANT_MISMATCH,
        }
    assert app.state.hm_store.leases_for(tenant_b)[foreign.id].status is LeaseStatus.ACTIVE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "secret",
    [
        "hm_dev_not-a-host-secret",
        "hm_rtr_not-a-router-secret",
        "hm_site_not-a-site-token",
        "hm_gw_not-a-gateway-secret",
    ],
)
async def test_machine_prefixes_are_not_a_renter_identity(
    app, http_client, secret
):
    _ready_agx(app)
    lease = _store_lease(
        app,
        MARKETPLACE_TENANT_ID,
        renter_user_id=uuid.UUID(DEFAULT_RENTER_SUB),
        activated_at=datetime.now(UTC) - timedelta(hours=2),
    )
    headers = {
        "X-Tenant-ID": str(MARKETPLACE_TENANT_ID),
        "Authorization": f"Bearer {secret}",
    }
    created = await http_client.post(
        "/api/v1/hypermesh/leases", headers=headers, json=_lease_body()
    )
    listed = await http_client.get("/api/v1/hypermesh/leases", headers=headers)
    shown = await http_client.get(
        f"/api/v1/hypermesh/leases/{lease.id}", headers=headers
    )
    completed = await http_client.post(
        f"/api/v1/hypermesh/leases/{lease.id}/complete", headers=headers
    )
    for response in (created, listed, shown, completed):
        assert response.status_code == 401, response.text
        assert response.json()["detail"] == LEASE_CREATE_AUTH_REQUIRED
    assert (
        app.state.hm_store.leases_for(MARKETPLACE_TENANT_ID)[lease.id].status
        is LeaseStatus.ACTIVE
    )
