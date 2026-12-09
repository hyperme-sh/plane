"""Legacy Panopticon JWT bridges are not accepted at the lease boundary."""

import time
import uuid

import jwt
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from api.core.config import settings
from hypermesh_service.lease_auth import require_lease_create_principal

TENANT = uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")


def request_for(payload):
    signed = jwt.encode(payload, settings.usable_api_key_exchange_secret(), algorithm="HS256")
    return Request({"type": "http", "headers": [(b"authorization", f"Bearer {signed}".encode())]})


def test_session_bridge_is_rejected():
    payload = {
        "iss": "https://panopticon.internal/tenant-session",
        "sub": str(uuid.uuid4()),
        "exp": int(time.time()) + 300,
        "panopticon_auth": "tenant_session",
        "tenant_id": str(TENANT),
        "azp": "controlplane-frontend",
        "realm_access": {"roles": ["renter"]},
    }
    with pytest.raises(HTTPException) as error:
        require_lease_create_principal(request_for(payload), TENANT)
    assert error.value.status_code == 401


@pytest.mark.parametrize("purpose", ["renter", "ir", "host_setup"])
def test_exchange_bridge_does_not_expand_purpose(purpose):
    payload = {
        "iss": "https://panopticon.internal/api-key",
        "sub": "apikey:test-only",
        "exp": int(time.time()) + 300,
        "panopticon_auth": "api_key",
        "https://panopticon.dev/tenant_id": str(TENANT),
        "purpose": purpose,
    }
    with pytest.raises(HTTPException) as error:
        require_lease_create_principal(request_for(payload), TENANT)
    assert error.value.status_code == 401