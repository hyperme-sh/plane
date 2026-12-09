from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID
"""Lease checkout verifies and forwards tenant-session / API-key exchange."""


import uuid
from datetime import UTC, datetime

import pytest

from api.infrastructure.persistence.tenant_membership import MARKETPLACE_TENANT_ID
from api.infrastructure.security.api_key_exchange_jwt import mint_api_key_session_jwt
from api.infrastructure.security.tenant_session_jwt import mint_tenant_session_jwt
from hypermesh_service.domain.models import LoadedInstanceState, PathBState, PlaneRole, SellState
from hypermesh_service.lease_auth import (
    LEASE_CREATE_AUTH_REQUIRED,
    LEASE_CREATE_PURPOSE_REQUIRED,
)
from hypermesh_service.service_user_map import bind_service_user
from conftest import DEFAULT_RENTER_SUB
from hypermesh_service.seed import (CATALOG_LLAMA_8B)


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


def _lease_body() -> dict[str, object]:
    return {"request_id": str(uuid.uuid4()),
        "kind": "p2_loaded_model",
        "catalog_id": CATALOG_LLAMA_8B,
        "device_id": str(FYBER_AGX_DEVICE_ID),
        "renter_user_id": DEFAULT_RENTER_SUB,
        "reserved_hours": 1,
        "purpose": "renter",
    }


@pytest.mark.asyncio
async def test_lease_forwards_tenant_session_bearer_to_payment_client(
    app, http_client, payment_client, tenant_headers
):
    _ready_agx(app)
    token = mint_tenant_session_jwt(
        claims={
            "sub": DEFAULT_RENTER_SUB,
            "email": "enroll-renter@example.com",
            "realm_access": {"roles": ["renter"]},
            "groups": ["renter"],
            "scope": "openid",
        },
        tenant_id=MARKETPLACE_TENANT_ID,
        extra_roles=["renter"],
    )
    bearer = f"Bearer {token}"
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers={**tenant_headers, "Authorization": bearer},
        json=_lease_body(),
    )
    assert created.status_code == 201, created.text
    assert payment_client.calls
    forwarded = payment_client.calls[-1]["authorization"]
    assert forwarded == bearer
    assert payment_client.calls[-1]["tenant_id"] == MARKETPLACE_TENANT_ID


@pytest.mark.asyncio
async def test_lease_forwards_purpose_service_exchange_jwt(
    app, http_client, payment_client, tenant_headers
):
    _ready_agx(app)
    key_id = uuid.uuid4()
    bind_service_user(key_id, uuid.UUID(DEFAULT_RENTER_SUB))
    token = mint_api_key_session_jwt(
        key_record_id=key_id,
        tenant_id=MARKETPLACE_TENANT_ID,
        scopes=[],
        purpose="service",
    )
    bearer = f"Bearer {token}"
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers={**tenant_headers, "Authorization": bearer},
        json=_lease_body(),
    )
    assert created.status_code == 201, created.text
    assert payment_client.calls[-1]["authorization"] == bearer


@pytest.mark.asyncio
async def test_lease_rejects_raw_keycloak_pasted_key_and_non_service_exchange(
    app, http_client, payment_client, tenant_headers
):
    _ready_agx(app)
    cases = [
        ("Bearer eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.e30.sig", 401),
        ("Bearer prefix.secret", 401),
        ("Bearer hm_site_not-a-real-site-token", 401),
    ]
    for authorization, status in cases:
        denied = await http_client.post(
            "/api/v1/hypermesh/leases",
            headers={**tenant_headers, "Authorization": authorization},
            json=_lease_body(),
        )
        assert denied.status_code == status, authorization
        assert denied.json()["detail"] == LEASE_CREATE_AUTH_REQUIRED
    for purpose in ("ir",):
        token = mint_api_key_session_jwt(
            key_record_id=uuid.uuid4(),
            tenant_id=MARKETPLACE_TENANT_ID,
            scopes=[],
            purpose=purpose,
        )
        denied = await http_client.post(
            "/api/v1/hypermesh/leases",
            headers={**tenant_headers, "Authorization": f"Bearer {token}"},
            json=_lease_body(),
        )
        assert denied.status_code == 401, purpose
        assert denied.json()["detail"] == LEASE_CREATE_PURPOSE_REQUIRED
    missing = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers={"X-Tenant-ID": str(MARKETPLACE_TENANT_ID)},
        json=_lease_body(),
    )
    assert missing.status_code == 401
    assert missing.json()["detail"] == LEASE_CREATE_AUTH_REQUIRED
    assert payment_client.calls == []
