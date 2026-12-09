"""Plane's self-use client contract with the separate authority."""
from datetime import UTC, datetime, timedelta
import json
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from hypermesh_service.self_use_contract import SelfUseContractClient, configured_authority

TOKEN = "local-plane-contract-authority-key"


PUBLISHER_METADATA = {
    "policy_revision": "a" * 64,
    "policy": {"reserved_hours": 1},
    "source_revision": "b" * 40,
}


@pytest.mark.parametrize(("metadata_fields", "overrides"), [
    ({}, {}),
    (PUBLISHER_METADATA, {}),
    ({}, {"rail": "external-provider"}),
    ({}, {"signed_by": "checkout"}),
    ({}, {"protocol": "other"}),
    ({}, {"tenant_id": "00000000-0000-4000-8000-000000000001"}),
])
@pytest.mark.asyncio
async def test_authority_reply_must_bind_the_self_use_contract(metadata_fields, overrides):
    tenant, lease, contract = uuid4(), uuid4(), uuid4()
    renter, host = str(uuid4()), str(uuid4())
    signed_at = datetime.now(UTC)
    until = signed_at + timedelta(hours=1)
    protocol = "hypermesh-self-use-contract/1"

    def respond(request):
        assert request.headers["X-Internal-Token"] == TOKEN
        assert request.headers["X-Tenant-ID"] == str(tenant)
        assert request.headers["Idempotency-Key"] == str(lease)
        if request.method == "GET":
            assert request.url.path == "/v1/meta"
            metadata = {"protocol": protocol, "writer": "self-use", "financial": False}
            return httpx.Response(200, json=metadata | metadata_fields)
        assert request.method == "POST"
        assert request.url.path == "/v1/contracts/fulfill"
        assert json.loads(request.content) == {
            "lease_id": str(lease), "reserved_hours": 1, "renter_subject": renter,
            "host_subject": host, "meters": ["wall_time", "capacity_block"],
        }
        return httpx.Response(200, json={
            "id": str(contract), "tenant_id": str(tenant), "lease_id": str(lease),
            "parties": [{"role": "renter", "subject": renter}, {"role": "host", "subject": host}],
            "meters": ["wall_time", "capacity_block"], "rail": "self-use", "status": "signed",
            "signed_by": "organization-self-use-authority", "signed_at": signed_at.isoformat(),
            "until": until.isoformat(), "protocol": protocol,
        } | overrides)

    client = SelfUseContractClient("http://authority", internal_token=TOKEN, transport=httpx.MockTransport(respond))
    args = dict(tenant_id=tenant, lease_id=lease, reserved_hours=1, renter_subject=renter, host_subject=host)
    if overrides:
        with pytest.raises(HTTPException):
            await client.fulfill(**args)
        assert client.take_acknowledged_until(contract) is None
    else:
        assert await client.fulfill(**args) == contract
        assert client.take_acknowledged_until(contract) == until
        assert client.take_acknowledged_until(contract) is None


@pytest.mark.parametrize(("field", "invalid"), [
    ("protocol", "other"),
    ("writer", "market"),
    ("financial", True),
    ("financial", 0),
    ("financial", None),
])
def test_authority_metadata_still_requires_the_self_use_contract(field, invalid):
    metadata = {"protocol": "hypermesh-self-use-contract/1", "writer": "self-use", "financial": False}
    metadata.update(PUBLISHER_METADATA)
    if invalid is None:
        del metadata[field]
    else:
        metadata[field] = invalid

    client = SelfUseContractClient("http://authority", internal_token=TOKEN)
    with pytest.raises(HTTPException, match="Self-use authority protocol mismatch"):
        client.validate_meta(metadata)


def test_explicit_authority_config_never_falls_back_on_partial_configuration(tmp_path, monkeypatch):
    monkeypatch.delenv("SELF_USE_CONTRACT_AUTHORITY_URL", raising=False)
    monkeypatch.delenv("SELF_USE_CONTRACT_AUTHORITY_TOKEN_FILE", raising=False)
    assert configured_authority() is None
    monkeypatch.setenv("SELF_USE_CONTRACT_AUTHORITY_URL", "http://authority:8080")
    with pytest.raises(HTTPException): configured_authority()
    monkeypatch.setenv("SELF_USE_CONTRACT_AUTHORITY_TOKEN_FILE", str(tmp_path / "absent"))
    with pytest.raises(HTTPException): configured_authority()
    (tmp_path / "key").write_text(TOKEN)
    monkeypatch.setenv("SELF_USE_CONTRACT_AUTHORITY_TOKEN_FILE", str(tmp_path / "key"))
    assert isinstance(configured_authority(), SelfUseContractClient)


def test_paid_checkout_still_selects_private_contract_owner(monkeypatch):
    from types import SimpleNamespace
    from hypermesh_service.interfaces.api.routes import _contract, _self_use_contract
    from hypermesh_service import self_use_contract
    private = object(); local = object()
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(contract_client=private)))
    monkeypatch.setattr(self_use_contract, "configured_authority", lambda: local)
    assert _contract(request) is private
    assert _self_use_contract(request) is local
