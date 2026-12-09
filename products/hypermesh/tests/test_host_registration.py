"""Auth boundaries and request validation do not require a database."""

import base64
import uuid

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from starlette.requests import Request

from api.infrastructure.security.tenant_session_jwt import mint_tenant_session_jwt, mint_host_setup_session
from hypermesh_service.host_registration import RegistrationCreate, SETUP_CLIENTS, principal


@pytest.mark.parametrize("memory_gb", [16, 64, 128, 512, 1024])
@pytest.mark.parametrize("gpu", ["Apple M4 Max", "metal accelerator"])
def test_experimental_apple_report_accepts_memory_variants(monkeypatch, memory_gb, gpu):
    from hypermesh_service.host_registration import HardwareReport, require_registration_hardware
    monkeypatch.setenv("FASTAPI_ENV", "test")
    report = HardwareReport(profile="apple-silicon", architecture="arm64", cpu="Apple M4 Max",
                            gpu=gpu, system_memory_bytes=memory_gb * 2**30,
                            model_memory_bytes=(memory_gb - 4) * 2**30)
    require_registration_hardware("darwin-arm64-lab", report)


@pytest.mark.parametrize("change", [
    {"profile": "jetson-agx"}, {"architecture": "amd64"},
    {"cpu": "Intel Core"}, {"cpu": "ARM"}, {"gpu": "NVIDIA"}, {"gpu": "Apple M5"},
    {"model_memory_bytes": 65 * 2**30},
])
def test_experimental_apple_report_rejects_inconsistent_hardware(monkeypatch, change):
    from hypermesh_service.host_registration import HardwareReport, require_registration_hardware
    monkeypatch.setenv("FASTAPI_ENV", "test")
    values = {"profile": "apple-silicon", "architecture": "arm64", "cpu": "Apple M4",
              "gpu": "metal accelerator", "system_memory_bytes": 64 * 2**30,
              "model_memory_bytes": 32 * 2**30, **change}
    with pytest.raises(HTTPException) as error:
        require_registration_hardware("darwin-arm64-lab", HardwareReport(**values))
    assert error.value.status_code == 409


def test_only_verified_native_and_browser_sessions_are_accepted():
    tenant_id = uuid.uuid4()
    for bearer in ("", "hm_dev_fake", "hm_site_fake", "not.a.jwt"):
        request = Request({"type": "http", "headers": [
            (b"authorization", f"Bearer {bearer}".encode()),
            (b"x-tenant-id", str(tenant_id).encode()),
        ]})
        with pytest.raises(HTTPException) as error:
            principal(request, SETUP_CLIENTS)
        assert error.value.status_code == 401


@pytest.mark.parametrize("claims", [
    {"azp": "controlplane-frontend"}, {"azp": "unrelated"},
    {"azp": "hypermesh-native", "hypermesh_smoke": True},
])
def test_native_endpoint_rejects_other_clients_and_smoke(claims):
    tenant_id = uuid.uuid4()
    token = mint_tenant_session_jwt(claims={"sub": str(uuid.uuid4()), **claims}, tenant_id=tenant_id)
    request = Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]})
    with pytest.raises(HTTPException) as error:
        principal(request, SETUP_CLIENTS)
    assert error.value.status_code == 403


def valid_body():
    return {
        "request_id": str(uuid.uuid4()), "host_name": "my-host", "class_id": "agx-large",
        "hardware": {"profile": "jetson-agx", "architecture": "arm64", "cpu": "ARM", "gpu": "NVIDIA",
                     "system_memory_bytes": 64 * 2**30, "model_memory_bytes": 32 * 2**30},
        "wg_public_key": base64.b64encode(bytes(range(32))).decode(),
        "device_secret_hash": "ab" * 32, "credential_prefix": "abcd1234",
    }


@pytest.mark.parametrize("change", [
    {"wg_public_key": base64.b64encode(bytes(32)).decode()},
    {"wg_public_key": "x" * 44}, {"device_secret_hash": "raw-secret"},
    {"host_name": "../host"}, {"host_name": "<script>"},
    {"host_org_id": str(uuid.uuid4())}, {"device_id": str(uuid.uuid4())},
    {"role": "plane"}, {"lab": True},
])
def test_registration_rejects_invalid_keys_names_and_authority_fields(change):
    with pytest.raises(ValidationError):
        RegistrationCreate.model_validate({**valid_body(), **change})


def test_hash_is_not_in_request_repr():
    body = RegistrationCreate.model_validate(valid_body())
    assert body.device_secret_hash not in repr(body)


def test_production_app_mounts_registration():
    from hypermesh_service.app import create_app
    paths = set(create_app(enable_db_middleware=False).openapi()["paths"])
    assert "/api/v1/hypermesh/host-registrations" in paths
    assert "/api/v1/hypermesh/host-registrations/{request_id}/complete" in paths


@pytest.mark.parametrize("client", SETUP_CLIENTS)
def test_setup_identity_is_accepted_but_cannot_approve_as_browser(client):
    tenant_id = uuid.uuid4()
    mint = mint_host_setup_session if client == "hypermesh-host-setup" else mint_tenant_session_jwt
    token = mint(
        claims={"sub": "owner", "email": "owner@example.com", "azp": client}, tenant_id=tenant_id,
    )
    request = Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]})
    assert principal(request, SETUP_CLIENTS)[1]["sub"] == "owner"
    with pytest.raises(HTTPException) as error:
        principal(request, ("controlplane-frontend",))
    assert error.value.status_code == 403


@pytest.mark.parametrize("header", [None, "other"])
def test_setup_session_is_not_generic_tenant_authority(header):
    from hypermesh_service.tenant import require_tenant_id
    tenant_id = uuid.uuid4()
    token = mint_host_setup_session(claims={"sub": "owner", "azp": "hypermesh-host-setup"}, tenant_id=tenant_id)
    headers = [(b"authorization", f"Bearer {token}".encode())]
    if header:
        headers.append((b"x-tenant-id", str(uuid.uuid4()).encode()))
    request = Request({"type": "http", "headers": headers})
    with pytest.raises(HTTPException):
        require_tenant_id(request)
    if header:
        with pytest.raises(HTTPException) as error:
            principal(request, SETUP_CLIENTS)
        assert error.value.status_code == 403
    else:
        assert principal(request, SETUP_CLIENTS)[0] == tenant_id


async def test_registration_inbox_uses_browser_and_scopes_open_rows(monkeypatch):
    from contextlib import asynccontextmanager
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from starlette.responses import Response

    from hypermesh_service import host_registration as registration

    tenant, organization, request_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    expires = datetime.now(UTC)
    selected = SimpleNamespace(
        id=request_id, request={"host_name": "HALO395-1", "private": "unlisted"},
        state="pending", expires_at=expires,
    )
    session = SimpleNamespace(scalars=AsyncMock(return_value=Mock(all=lambda: [selected])))

    @asynccontextmanager
    async def transaction(request, clients):
        assert clients == (registration.BROWSER_CLIENT,)
        yield session, tenant, "owner-subject", organization

    monkeypatch.setattr(registration, "transaction", transaction)
    response = Response()
    entries = await registration.registration_inbox(Request({"type": "http"}), response)
    statement = session.scalars.call_args.args[0]
    compiled = statement.compile()
    assert (tenant, "owner-subject", organization, ["pending", "approved"]) == tuple(
        compiled.params[key] for key in ("tenant_id_1", "owner_sub_1", "host_org_id_1", "state_1")
    )
    assert "expires_at >" in str(compiled)
    assert response.headers["Cache-Control"] == "no-store"
    assert [entry.model_dump() for entry in entries] == [
        dict(request_id=request_id, host_name="HALO395-1", state="pending", expires_at=expires),
    ]


@pytest.mark.parametrize("timestamp, valid", [("2026-11-05T09:00:00Z", True),
                                               ("2999-01-01T00:00:00Z", False),
                                               ("2026-11-05T09:00:00", False),
                                               (None, False)])
def test_registration_terms_headers(timestamp, valid):
    from hypermesh_service.host_registration import registration_terms

    headers = [(b"x-host-terms-version", b"2026-11-05-r1"), (b"x-host-terms-sha256", b"a" * 64)]
    if timestamp is not None:
        headers.append((b"x-host-terms-accepted-at", timestamp.encode()))
    request = Request({"type": "http", "headers": headers})
    if valid:
        assert registration_terms(request) == {
            "terms_version": "2026-11-05-r1", "terms_sha256": "a" * 64, "accepted_at": timestamp,
        }
    else:
        with pytest.raises(HTTPException, match="Invalid Host Terms acceptance"):
            registration_terms(request)
