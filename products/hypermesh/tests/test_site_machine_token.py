from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from hypermesh_service.domain.models import (
    SITE_TOKEN_HEAD,
    SiteMachinePrincipal,
    SiteMachineToken,
    SiteMachineTokenCreate,
    hash_site_token,
    looks_like_site_machine_token,
)
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.seed import (MARKETPLACE_TENANT_ID)
from hypermesh_service.site_auth import (
    INVALID_SITE_TOKEN,
    SITE_TOKEN_REQUIRED,
    require_site_machine_token,
    require_token_site_id,
    verify_site_machine_token,
)
from hypermesh_service.store import HypermeshStore, new_seeded_store
from conftest import agent_headers, enroll_seed_secret, internal_settle_headers


SITE_ID = "net-tn-cottage"


class _Req:
    def __init__(self, headers: dict, tenant_id=None):
        self.headers = headers
        self.state = type("S", (), {"tenant_id": tenant_id})()


async def _mint(http_client, tenant_headers, **body):
    payload = {"site_id": SITE_ID, **body}
    return await http_client.post(
        "/api/v1/hypermesh/site-tokens",
        headers=tenant_headers,
        json=payload,
    )


@pytest.mark.asyncio
async def test_mint_verify_and_openapi(http_client, tenant_headers):
    spec = await http_client.get("/openapi.json")
    assert spec.status_code == 200
    paths = spec.json()["paths"]
    assert "/api/v1/hypermesh/site-tokens" in paths
    assert "post" in paths["/api/v1/hypermesh/site-tokens"]
    assert "/api/v1/hypermesh/site-tokens/me" in paths
    schemas = spec.json()["components"]["schemas"]
    assert "SiteMachineTokenIssued" in schemas
    assert "SiteMachinePrincipal" in schemas
    token_desc = schemas["SiteMachineTokenIssued"]["properties"]["token"]["description"]
    assert "spanopticon-machine-site-token" in token_desc
    assert "hm_gw_" not in spec.json()["info"]["description"]

    minted = await _mint(http_client, tenant_headers, name="cottage edge")
    assert minted.status_code == 201, minted.text
    body = minted.json()
    token = body["token"]
    assert token.startswith(SITE_TOKEN_HEAD)
    assert body["site_id"] == SITE_ID
    assert body["credential_prefix"] == token.removeprefix(SITE_TOKEN_HEAD)[:8]
    assert "secret_hash" not in body

    listed = await http_client.get("/api/v1/hypermesh/site-tokens", headers=tenant_headers)
    assert listed.status_code == 200
    rows = listed.json()
    assert len(rows) == 1
    assert rows[0]["id"] == body["id"]
    assert rows[0]["site_id"] == SITE_ID
    assert "token" not in rows[0]
    assert "secret_hash" not in rows[0]
    assert SITE_TOKEN_HEAD not in listed.text

    me = await http_client.get(
        "/api/v1/hypermesh/site-tokens/me",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert me.status_code == 200, me.text
    assert me.json()["site_id"] == SITE_ID
    assert me.json()["token_id"] == body["id"]
    assert me.json()["tenant_id"] == str(MARKETPLACE_TENANT_ID)


@pytest.mark.asyncio
async def test_verify_rejects_garbage_and_wrong_identities(
    http_client, tenant_headers, tenant_b
):
    minted = await _mint(http_client, tenant_headers)
    assert minted.status_code == 201, minted.text
    live = minted.json()["token"]

    host = await enroll_seed_secret(http_client, tenant_headers)
    gateway = await http_client.post(
        "/api/v1/hypermesh/internal/gateways",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        params={"name": "site-token-guard-gateway"},
    )
    assert gateway.status_code == 201, gateway.text
    hm_gw = gateway.json()["service_secret"]
    assert hm_gw.startswith("hm_gw_")

    garbage = [
        {},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer not-a-token"},
        {"Authorization": "Bearer noperiod"},
        {"Authorization": f"Bearer {host}"},
        {"Authorization": f"Bearer {hm_gw}"},
        {"Authorization": "Bearer hm1.payload.sig"},
        {"Authorization": "Bearer pk_test.renter-key"},
        {"Authorization": "Bearer aaa.bbb.ccc"},
        {"Authorization": "Bearer hm_site_"},
        {"Authorization": "Bearer hm_site_nope"},
    ]
    for headers in garbage:
        refused = await http_client.get("/api/v1/hypermesh/site-tokens/me", headers=headers)
        assert refused.status_code == 401, (headers, refused.text)
        assert refused.json()["detail"] in {SITE_TOKEN_REQUIRED, INVALID_SITE_TOKEN}

    matched = await http_client.get(
        "/api/v1/hypermesh/site-tokens/me",
        headers={**tenant_headers, "Authorization": f"Bearer {live}"},
    )
    assert matched.status_code == 200, matched.text

    crossed = await http_client.get(
        "/api/v1/hypermesh/site-tokens/me",
        headers={
            "X-Tenant-ID": str(tenant_b),
            "Authorization": f"Bearer {live}",
        },
    )
    assert crossed.status_code == 403

    bad_tenant = await http_client.get(
        "/api/v1/hypermesh/site-tokens/me",
        headers={
            "X-Tenant-ID": "not-a-uuid",
            "Authorization": f"Bearer {live}",
        },
    )
    assert bad_tenant.status_code == 400


@pytest.mark.asyncio
async def test_revoke_and_expiry_reject(http_client, tenant_headers, app):
    minted = await _mint(http_client, tenant_headers)
    token = minted.json()["token"]
    token_id = minted.json()["id"]

    missing = await http_client.delete(
        f"/api/v1/hypermesh/site-tokens/{uuid.uuid4()}",
        headers=tenant_headers,
    )
    assert missing.status_code == 404
    revoked = await http_client.delete(
        f"/api/v1/hypermesh/site-tokens/{token_id}",
        headers=tenant_headers,
    )
    assert revoked.status_code == 204
    refused = await http_client.get(
        "/api/v1/hypermesh/site-tokens/me",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert refused.status_code == 401

    short = await _mint(http_client, tenant_headers, expires_in_seconds=60)
    assert short.status_code == 201, short.text
    short_token = short.json()["token"]
    store = app.state.hm_store
    principal = verify_site_machine_token(store, short_token)
    assert principal is not None
    expired = verify_site_machine_token(
        store,
        short_token,
        now=datetime.now(UTC) + timedelta(hours=1),
    )
    assert expired is None


def test_verify_helper_and_body_site_id_match():
    store = new_seeded_store(MemoryPersistSession())
    raw = "hm_site_" + "a" * 24
    row = SiteMachineToken(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        site_id=SITE_ID,
        secret_hash=hash_site_token(raw),
        credential_prefix="aaaaaaaa",
        created_at=datetime.now(UTC),
    )
    store.site_tokens_for(MARKETPLACE_TENANT_ID)[row.id] = row
    principal = verify_site_machine_token(store, raw)
    assert principal == SiteMachinePrincipal(
        site_id=SITE_ID,
        token_id=row.id,
        tenant_id=MARKETPLACE_TENANT_ID,
        credential_prefix="aaaaaaaa",
    )
    assert require_token_site_id(principal, SITE_ID).site_id == SITE_ID
    with pytest.raises(HTTPException) as exc:
        require_token_site_id(principal, "other-site")
    assert exc.value.status_code == 401
    assert verify_site_machine_token(store, "hm_gw_test") is None
    assert verify_site_machine_token(store, "hm_dev_box-secret") is None
    assert looks_like_site_machine_token(raw) is True
    assert looks_like_site_machine_token("hm_gw_test") is False

    req = _Req({"Authorization": f"Bearer {raw}"})
    asserted = require_site_machine_token(req, store)
    assert asserted.site_id == SITE_ID
    with pytest.raises(HTTPException) as missing:
        require_site_machine_token(_Req({}), store)
    assert missing.value.status_code == 401
    assert missing.value.detail == SITE_TOKEN_REQUIRED


def test_persist_survives_site_token_and_create_validates_site_id():
    session = MemoryPersistSession()
    first = new_seeded_store(session)
    row = SiteMachineToken(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        site_id=SITE_ID,
        secret_hash=hash_site_token("hm_site_persist-secret"),
        credential_prefix="persist-",
        created_at=datetime.now(UTC),
    )
    first.site_tokens_for(MARKETPLACE_TENANT_ID)[row.id] = row
    second = HypermeshStore(session)
    restored = second.site_tokens_for(MARKETPLACE_TENANT_ID)[row.id]
    assert restored.site_id == SITE_ID
    assert restored.secret_hash == row.secret_hash
    assert restored.credential_prefix == "persist-"
    assert "secret_hash" not in restored.model_dump()

    naive = SiteMachineToken(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        site_id=SITE_ID,
        secret_hash="abc",
        created_at=datetime.now(UTC),
        expires_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1),
    )
    assert naive.is_live(datetime.now().replace(tzinfo=None)) is True
    revoked_row = naive.model_copy(update={"revoked_at": datetime.now(UTC)})
    assert revoked_row.is_live() is False
    assert SiteMachineTokenCreate(site_id="Net-TN-Cottage").site_id == SITE_ID
    with pytest.raises(ValidationError):
        SiteMachineTokenCreate(site_id="NOT OK")
    with pytest.raises(ValidationError):
        SiteMachineTokenCreate(site_id="x")


@pytest.mark.asyncio
async def test_mint_requires_tenant_and_rejects_bad_site_id(http_client, tenant_headers):
    missing = await http_client.post(
        "/api/v1/hypermesh/site-tokens",
        json={"site_id": SITE_ID},
    )
    assert missing.status_code == 400
    bad = await _mint(http_client, tenant_headers, site_id="NOT OK")
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_host_secret_cannot_mint_or_pass_as_site_token(http_client, tenant_headers):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    me = await http_client.get("/api/v1/hypermesh/site-tokens/me", headers=headers)
    assert me.status_code == 401
