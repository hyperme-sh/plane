from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from hypermesh_service import api_keys as keys


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("USER_SCOPED_AUTHORITY_REQUIRED", "1")
    app = FastAPI()
    app.include_router(keys.router, prefix="/api/v1")
    app.state.hm_store = Mock()
    tenant, org = uuid4(), uuid4()
    grant = keys.authority.Selection(tenant, org, "network", "organization", "person", "startup-v1", "a"*64)
    claims = dict(iss=keys.authority.ISSUER, spanopticon_auth=keys.authority.SPANOPTICON_AUTH,
                  sub="person", tenant_id=str(tenant), organization_id=str(org),
                  scope_version=1, scope_kind="organization", network_id="network",
                  scope_generation="startup-v1", scope_manifest_sha256="a"*64)
    monkeypatch.setattr(keys, "try_decode_tenant_session_jwt", lambda token: claims if token == "session" else None)
    monkeypatch.setattr(keys, "api_keys_internal_tokens", lambda: ("gateway",))
    authorize = AsyncMock(return_value=grant)
    monkeypatch.setattr(keys.authority, "authorize", authorize)
    db = Mock()

    @contextmanager
    def transaction(request, tid):
        assert tid == tenant
        yield db

    monkeypatch.setattr(keys, "transaction", transaction)
    row = dict(id=uuid4(), tenant_id=tenant, organization_id=org, created_by_sub="person",
               scope_generation=grant.generation, scope_manifest_sha256=grant.manifest_sha256,
               network_id="network", name="test", purpose="renter", scopes=[], created_at=datetime.now(UTC),
               key_prefix="prefix", key_fingerprint="a"*64, secret_hash="private")
    result = db.execute.return_value.mappings.return_value
    result.one_or_none.return_value = row
    db.scalar.return_value = row["id"]
    with TestClient(app, headers={"X-Tenant-ID": str(tenant), "Authorization": "Bearer session"}) as client:
        yield SimpleNamespace(client=client, row=row, db=db, result=result, grant=grant, claims=claims,
                              authorize=authorize, store=app.state.hm_store)


def test_scoped_crud(api):
    api.db.scalar.return_value = None
    path = "/api/v1/api-keys"
    created = api.client.post(path, json={"name": "test"}, headers={"Idempotency-Key": str(uuid4())})
    assert created.status_code == 201 and created.headers["cache-control"] == "no-store"
    assert created.json()["api_key"] == created.json()["secret_plaintext"]
    assert "secret_hash" not in created.json()
    assert created.json()["organization_id"] == str(api.grant.organization_id)
    api.result.__iter__ = Mock(return_value=iter([api.row]))
    listed = api.client.get(path).json()
    assert len(listed) == 1 and "api_key" not in listed[0] and "secret_plaintext" not in listed[0]
    params = api.db.execute.call_args.args[1]
    assert params["org"] == api.grant.organization_id and params["owner"] == "person"
    target = path + "/" + str(api.row["id"])
    assert api.client.patch(target, json={"name":"renamed"}).status_code == 200
    assert api.db.execute.call_args.args[1]["name"] == "renamed"
    assert api.client.delete(target).status_code == 204
    assert "revoked_at=coalesce" in str(api.db.execute.call_args.args[0])
    api.result.one_or_none.return_value = None
    assert api.client.post(path, json={}).status_code == 409
    assert api.client.delete(target).status_code == 404


def test_authority_and_tenant_required(api):
    path = "/api/v1/api-keys"
    assert api.client.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 403
    assert api.client.get(path, headers={"X-Tenant-ID": str(uuid4())}).status_code == 403
    api.authorize.side_effect = HTTPException(403, "denied")
    assert api.client.post(path, json={}).status_code == 403
    expired = (datetime.now(UTC)-timedelta(seconds=1)).isoformat()
    assert api.client.post(path, json={"expires_at": expired}).status_code == 422
    api.db.execute.assert_not_called()


def test_validation_and_touch(api):
    path = "/api/v1/internal/validate"
    headers = {"X-Internal-Token":"gateway"}
    raw = "prefix.secret"
    body = {"tenant_id": str(api.grant.tenant_id), "api_key": raw}
    api.row.update(key_fingerprint=keys.hashlib.sha256(raw.encode()).hexdigest(),
                   secret_hash=keys.verifier("secret", "prefix"))
    assert api.client.post(path, json=body).status_code == 401
    assert api.client.post(path, headers=headers, json=dict(body, tenant_id=str(uuid4()))).status_code == 403
    assert not api.client.post(path, headers=headers, json=dict(body, api_key="prefix.wrong")).json()["valid"]
    api.db.scalar.assert_not_called()
    valid = api.client.post(path, headers=headers, json=body).json()
    assert valid["valid"] and valid["organization_id"] == str(api.grant.organization_id)
    touch = "/api/v1/internal/touch"
    assert api.client.post(touch, headers=headers, json={"key_id": valid["key_id"]}).status_code == 204
    assert api.db.scalar.call_count == 2
    api.authorize.side_effect = HTTPException(403, "inactive owner")
    assert not api.client.post(path, headers=headers, json=body).json()["valid"]
    assert api.db.scalar.call_count == 2


@pytest.mark.parametrize("condition", ["revoked_at IS NULL", "expires_at > clock_timestamp()", "tenant_id=:tenant"])
def test_validation_and_touch_only_active(api, condition):
    api.result.one_or_none.return_value = None
    headers = {"X-Internal-Token":"gateway"}
    body = {"tenant_id": str(api.grant.tenant_id), "api_key":"prefix.secret"}
    assert not api.client.post("/api/v1/internal/validate", headers=headers, json=body).json()["valid"]
    assert condition in str(api.db.execute.call_args.args[0])
    api.client.post("/api/v1/internal/touch", headers=headers, json={"key_id": str(api.row["id"])})
    assert condition in str(api.db.execute.call_args.args[0])
    api.db.scalar.assert_not_called()


def test_gateway_discovery_survives_restart_and_revocation(monkeypatch):
    tid = uuid4()
    store = Mock()
    store.renter_key_index.return_value = []
    store.renter_key_fingerprints_for.return_value = set()
    store.ir_key_fingerprints_for.return_value = set()
    store.revoked_key_fingerprints_for.return_value = set()
    org = uuid4()
    rows = [(tid, org, "fp", "renter", False)]
    monkeypatch.setattr(keys, "discovery", lambda *args: rows)
    for overlap in (False, True):
        if overlap:
            store.renter_key_index.return_value = [(tid, "fp", "renter")]
            store.renter_key_fingerprints_for.return_value = {"fp"}
        legacy, scoped = keys.gateway_index(None, store)
        assert not legacy and len(scoped) == 1
        assert scoped[0].organization_id == org and scoped[0].tenant_id == tid
        assert keys.ticket_registry(None, store, tid) == ([], [], [], scoped)
    rows[0] = (tid, org, "fp", "renter", True)
    assert keys.gateway_index(None, store) == ([], [])
    assert keys.ticket_registry(None, store, tid) == ([], [], ["fp"], [])


@pytest.mark.parametrize("purpose, scopes", [
    ("service", []), ("service-account", []), ("ir", []), ("renter", ["extra"])
])
def test_organization_keys_cannot_supply_wider_authority(api, purpose, scopes):
    response = api.client.post("/api/v1/api-keys", json={"purpose": purpose, "scopes": scopes})
    assert response.status_code == 403
    api.db.execute.assert_not_called()
    api.row.update(purpose=purpose, scopes=scopes)
    headers = {"X-Internal-Token":"gateway"}
    body = {"tenant_id": str(api.grant.tenant_id), "api_key":"prefix.secret"}
    assert not api.client.post("/api/v1/internal/validate", headers=headers, json=body).json()["valid"]
    api.client.post("/api/v1/internal/touch", headers=headers, json={"key_id": str(api.row["id"])})
    api.authorize.assert_not_called()
    api.db.scalar.assert_not_called()


@pytest.mark.parametrize("setting", [None, "0", "true"])
def test_exchange_requires_scoped_authority(api, monkeypatch, setting):
    if setting is None:
        monkeypatch.delenv("USER_SCOPED_AUTHORITY_REQUIRED")
    else:
        monkeypatch.setenv("USER_SCOPED_AUTHORITY_REQUIRED", setting)
    headers = {"X-Internal-Token": "gateway"}
    body = {"tenant_id": str(api.grant.tenant_id), "api_key": "prefix.secret"}
    reply = api.client.post("/api/v1/internal/validate", headers=headers, json=body)
    assert reply.status_code == 200 and reply.json()["valid"] is False
    api.db.execute.assert_not_called()
    api.db.scalar.assert_not_called()


def test_closed_owner_cannot_mint(api):
    api.db.scalar.return_value = datetime.now(UTC)
    assert api.client.post("/api/v1/api-keys", json={"name": "test"}).status_code == 403
    assert all("INSERT INTO api_keys" not in str(call.args[0]) for call in api.db.execute.call_args_list)


def test_owner_closure_replay_and_mismatch(api, monkeypatch):
    from hypermesh_service import key_closure

    app = FastAPI()
    app.include_router(key_closure.router)
    client = TestClient(app)
    closed = datetime.now(UTC) - timedelta(seconds=10)
    body = {"subject": "person", "closed_at": closed.isoformat()}
    headers = {"X-Tenant-ID": str(api.grant.tenant_id), "X-Account-Lifecycle-Token": "test"}
    path = "/api-keys/internal/close-owner"
    monkeypatch.setattr(key_closure.lifecycle, "authorized_call", lambda headers, mutation: mutation)
    permit = AsyncMock()
    monkeypatch.setattr(key_closure.lifecycle, "require_closure_permit", permit)
    assert client.post(path, json=body).status_code == 403
    api.db.scalar.side_effect = [None, closed, closed + timedelta(seconds=1)]
    api.result.all.return_value = [{"id": api.row["id"], "purpose": "renter", "fingerprint": "a"*64}]
    first = client.post(path, json=body, headers=headers)
    assert first.status_code == 200 and first.json()["keys"][0]["id"] == str(api.row["id"])
    assert client.post(path, json=body, headers=headers).json() == first.json()
    assert client.post(path, json=body, headers=headers).status_code == 409
    assert permit.await_count == 3
    commands = [str(call.args[0]) for call in api.db.execute.call_args_list]
    assert sum("INSERT INTO api_key_owner_closures" in sql for sql in commands) == 1
    assert sum("UPDATE api_keys SET revoked_at" in sql for sql in commands) == 2


@pytest.mark.parametrize("network,banned", [(False, False), (True, True), (True, False)])
def test_key_owner_snapshot(monkeypatch, network, banned):
    from hypermesh_service import organization_memberships as directory
    import json

    body = directory.KeyOwner(tenant_id=uuid4(), organization_id=uuid4(), subject="person",
                              network_id="example", request_id=uuid4())
    db = Mock()
    db.scalar.side_effect = [network, banned]
    db.execute.return_value.mappings.return_value.one_or_none.side_effect = [
        {"id": uuid4(), "admin": False}, {"admin": True, "member": True, "purchase": False},
    ]

    @contextmanager
    def snapshot(request, tenant, credential):
        assert tenant == body.tenant_id and credential == directory.USER_ORG_DIRECTORY
        yield db

    monkeypatch.setattr(directory, "snapshot", snapshot)
    if not network or banned:
        with pytest.raises(HTTPException) as exc:
            directory.key_owner(body, Mock())
        assert exc.value.status_code == 403
    else:
        response = directory.key_owner(body, Mock())
        assert json.loads(response.body) == dict(body.model_dump(mode="json"), admin=True,
                                                 readable=True, purchase=False)
