"""Re-enrolling a host name for the same owner retires the old install.

Retirement also reaches the credential authority: the old install's signing
key, management and contract credentials, and host connections are revoked.
"""

from __future__ import annotations

import base64
import secrets
import uuid

import pytest
from fastapi import HTTPException

from hypermesh_service import machine_identity as mi
from conftest import agent_headers
from conftest import as_operator


def _device(host_org: uuid.UUID, serial: str | None = None) -> dict:
    return {
        "class_id": "nx-volume",
        "host_org_id": str(host_org),
        "serial": serial or "REPLACE-" + secrets.token_hex(4),
        "path_a": {
            "sku": "Super J4012",
            "vendor": "Seeed",
            "module": "Orin NX 16GB",
            "intake_result": "accepted",
            "identity": "replace-" + secrets.token_hex(4),
        },
    }


async def _enroll(client, headers, host_org, name, serial=None):
    created = await client.post("/api/v1/hypermesh/devices", headers=as_operator(headers), json=_device(host_org, serial))
    assert created.status_code == 201, created.text
    return await client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=headers,
        json={
            "enroll_token": created.json()["issued_enroll_token"],
            "host_name": name,
            "wg_public_key": base64.b64encode(secrets.token_bytes(32)).decode(),
        },
    )


async def _devices(client, headers) -> dict:
    listed = await client.get("/api/v1/hypermesh/devices", headers=as_operator(headers))
    assert listed.status_code == 200, listed.text
    return {row["id"]: row for row in listed.json()}


@pytest.fixture
def authority(monkeypatch):
    calls: list[tuple[str, str]] = []
    state = {"fail": False}

    async def relay(tenant_id, operation, payload, **kwargs):
        calls.append((operation, payload["device_id"]))
        if state["fail"] is True or kwargs.get("authority_id") == state["fail"]:
            raise HTTPException(503, "authority unavailable")
        return {"revoked": True, "connections_disabled": 1}

    monkeypatch.setattr(mi, "authority", relay)
    monkeypatch.delenv("AIUDITOR_IDENTITY_AUTHORITIES", raising=False)
    monkeypatch.setenv("AIUDITOR_SERVICE_URL", "https://aiuditor.invalid")
    monkeypatch.setenv("AIUDITOR_INTERNAL_TOKEN", "placeholder-not-a-credential")
    return calls, state


@pytest.mark.asyncio
async def test_same_owner_reenroll_retires_the_old_install(http_client, tenant_headers, authority):
    calls, _ = authority
    owner, name = uuid.uuid4(), "replace-" + secrets.token_hex(4)
    first = await _enroll(http_client, tenant_headers, owner, name)
    assert first.status_code == 200, first.text
    second = await _enroll(http_client, tenant_headers, owner, name)
    assert second.status_code == 200, second.text
    old, new = first.json()["device_id"], second.json()["device_id"]
    assert calls == [("revoke", old)]
    rows = await _devices(http_client, tenant_headers)
    assert old not in rows  # archived installs leave the device list
    assert rows[new]["enrolled"] is True and rows[new]["host_name"] == name
    refused = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=agent_headers(tenant_headers, first.json()["device_secret"]),
        json={"device_id": old, "uptime_s": 1},
    )
    assert refused.status_code == 401


@pytest.mark.asyncio
async def test_another_owner_cannot_take_an_enrolled_name(http_client, tenant_headers, authority):
    calls, _ = authority
    name = "replace-" + secrets.token_hex(4)
    first = await _enroll(http_client, tenant_headers, uuid.uuid4(), name)
    assert first.status_code == 200, first.text
    other = await _enroll(http_client, tenant_headers, uuid.uuid4(), name)
    assert other.status_code == 409
    assert calls == []
    assert (await _devices(http_client, tenant_headers))[first.json()["device_id"]]["enrolled"] is True


@pytest.mark.asyncio
async def test_retirement_fails_closed_until_credentials_are_revoked(
    http_client, tenant_headers, authority
):
    calls, state = authority
    first = await _enroll(http_client, tenant_headers, uuid.uuid4(), "replace-" + secrets.token_hex(4))
    assert first.status_code == 200, first.text
    device = first.json()["device_id"]
    state["fail"] = True
    pending = await http_client.post(f"/api/v1/hypermesh/devices/{device}/deenroll", headers=as_operator(tenant_headers))
    assert pending.status_code == 503
    assert (await _devices(http_client, tenant_headers))[device]["enrolled"] is True
    state["fail"] = False
    retired = await http_client.post(f"/api/v1/hypermesh/devices/{device}/deenroll", headers=as_operator(tenant_headers))
    assert retired.status_code == 200, retired.text
    assert retired.json()["enrolled"] is False
    assert calls == [("revoke", device), ("revoke", device)]


@pytest.mark.asyncio
async def test_retirement_without_an_authority_stays_local(monkeypatch):
    monkeypatch.delenv("AIUDITOR_IDENTITY_AUTHORITIES", raising=False)
    monkeypatch.delenv("AIUDITOR_SERVICE_URL", raising=False)
    monkeypatch.delenv("AIUDITOR_INTERNAL_TOKEN", raising=False)
    assert await mi.revoke_retired_host(uuid.uuid4(), uuid.uuid4()) is False


@pytest.mark.asyncio
async def test_enroll_token_never_replaces_a_browser_registered_install(
    http_client, tenant_headers, authority
):
    calls, _ = authority
    owner, name = uuid.uuid4(), "replace-" + secrets.token_hex(4)
    first = await _enroll(http_client, tenant_headers, owner, name, serial=f"installation:{uuid.uuid4()}")
    assert first.status_code == 200, first.text
    second = await _enroll(http_client, tenant_headers, owner, name)
    assert second.status_code == 409
    assert calls == []


@pytest.fixture
def two_authorities(authority, monkeypatch):
    monkeypatch.setenv(
        "AIUDITOR_IDENTITY_AUTHORITIES",
        '{"a":{"url":"https://a.invalid","token":"placeholder-a"},'
        '"b":{"url":"https://b.invalid","token":"placeholder-b"}}',
    )
    return authority


@pytest.mark.asyncio
async def test_partial_revocation_still_retires_the_host(http_client, tenant_headers, two_authorities):
    calls, state = two_authorities
    first = await _enroll(http_client, tenant_headers, uuid.uuid4(), "replace-" + secrets.token_hex(4))
    assert first.status_code == 200, first.text
    device = first.json()["device_id"]
    state["fail"] = "b"
    pending = await http_client.post(f"/api/v1/hypermesh/devices/{device}/deenroll", headers=as_operator(tenant_headers))
    assert pending.status_code == 503
    assert device not in await _devices(http_client, tenant_headers)
    state["fail"] = False
    retried = await http_client.post(f"/api/v1/hypermesh/devices/{device}/deenroll", headers=as_operator(tenant_headers))
    assert retried.status_code == 200, retried.text
    assert calls == [("revoke", device)] * 4


@pytest.mark.asyncio
async def test_replacement_proceeds_after_partial_revocation(http_client, tenant_headers, two_authorities):
    _, state = two_authorities
    owner, name = uuid.uuid4(), "replace-" + secrets.token_hex(4)
    first = await _enroll(http_client, tenant_headers, owner, name)
    assert first.status_code == 200, first.text
    state["fail"] = "b"
    second = await _enroll(http_client, tenant_headers, owner, name)
    assert second.status_code == 200, second.text
    assert first.json()["device_id"] not in await _devices(http_client, tenant_headers)
    state["fail"] = True
    third = await _enroll(http_client, tenant_headers, owner, name)
    assert third.status_code == 503
    assert second.json()["device_id"] in await _devices(http_client, tenant_headers)
