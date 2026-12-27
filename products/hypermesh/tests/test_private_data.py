from unittest.mock import MagicMock
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service import private_data as data


@pytest.fixture
def peer(monkeypatch):
    app = FastAPI()
    app.include_router(data.router)
    app.state.hm_persist = MagicMock()
    for name in (data.STATUS, data.REPLAY, data.PAYMENT):
        monkeypatch.setenv(name, name)
    with TestClient(app, base_url="https://plane.example/hypermesh/internal/") as client:
        yield client, app.state.hm_persist.engine.begin.return_value


def test_exact_status_and_fail_closed(peer):
    client, tx = peer
    client.headers["Authorization"] = "Bearer " + data.STATUS
    db = tx.__enter__.return_value
    db.scalar.return_value = True
    assert client.post("user/status", json={"subject": "person"}).json() == {"blocked": True}
    assert client.post("user/status", json={"subject": "apikey:123"}).status_code == 422
    db.scalar.side_effect = SQLAlchemyError("private")
    assert client.get("user/status/ready").status_code == 503


def test_consume_only_after_commit(peer):
    client, tx = peer
    path = "acl/checkpoints/consume"
    body = {"request_hash": "a" * 64, "consumed_at": 1, "timeout_ms": 500}
    client.headers["Authorization"] = "Bearer " + data.STATUS
    assert client.post(path, json=body).status_code == 403
    client.headers["Authorization"] = "Bearer " + data.REPLAY
    db = tx.__enter__.return_value
    db.scalar.side_effect = ["a" * 64, None, "a" * 64]
    assert client.post(path, json=body).json() == {"consumed": True, "request_hash": "a" * 64}
    assert client.post(path, json=body).status_code == 409
    tx.__exit__.side_effect = SQLAlchemyError("private")
    assert client.post(path, json=body).status_code == 503


def test_payment_credential_isolated(peer):
    client, tx = peer
    tenant = uuid4()
    path = f"payments/{tenant}/provider-settings"
    client.headers["Authorization"] = "Bearer " + data.REPLAY
    assert client.get(path).status_code == 403
    client.headers["Authorization"] = "Bearer " + data.PAYMENT
    db = tx.__enter__.return_value
    db.execute.return_value.all.return_value = [("fixture",)]
    reply = client.get(path)
    assert reply.headers["cache-control"] == "no-store"
    assert reply.json() == {"tenant_id": str(tenant), "configured": True, "key": "fixture"}
    assert db.execute.call_args.args[1] == {"tenant": tenant}
    db.execute.return_value.all.return_value = [("one",), ("two",)]
    assert client.get(path).status_code == 409


def test_reset_target_requires_active_binding(peer, monkeypatch):
    client, tx = peer
    monkeypatch.setenv(data.RESET, data.RESET)
    path = "user/reset-target"
    body = {"tenant_id": str(uuid4()), "user_id": str(uuid4()), "email": "A@example.org"}
    client.headers["Authorization"] = "Bearer " + data.STATUS
    assert client.post(path, json=body).status_code == 403
    client.headers["Authorization"] = "Bearer " + data.RESET
    db = tx.__enter__.return_value
    db.execute.return_value.one_or_none.side_effect = [
        None, None, ("sub", "other@example.org"), ("sub", "a@example.org")
    ]
    assert client.get(path + "/ready").json() == {"ready": True}
    assert client.post(path, json=body).status_code == 409
    assert client.post(path, json=body).status_code == 409
    response = client.post(path, json=body)
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {**body, "subject": "sub", "email": "a@example.org"}
    query = str(db.execute.call_args.args[0])
    assert "t.is_active" in query and "u.is_active" in query and "u.deleted_at IS NULL" in query


def test_keyring_conflict_commits_floor_before_rejection(peer, monkeypatch):
    client, tx = peer
    monkeypatch.setenv(data.KEYRING, data.KEYRING)
    body = {"principal": "a" * 64 + "." + "b" * 64, "head": 4, "kind": "wraps",
            "expected_generation": 2, "ciphertext": "ff"}
    path = "acl/keyring/change"
    client.headers["Authorization"] = "Bearer " + data.REPLAY
    assert client.post(path, json=body).status_code == 403
    client.headers["Authorization"] = "Bearer " + data.KEYRING
    db = tx.__enter__.return_value
    rows = db.execute.return_value.mappings.return_value
    rows.one_or_none.return_value = {"head_floor": 2, "wrap_generation": 1}
    assert client.post(path, json=body).status_code == 409
    tx.__exit__.assert_called_once_with(None, None, None)
    assert "SET head_floor" in str(db.execute.call_args.args[0])
    assert client.post(path, json={**body, "head": 1}).status_code == 409
    assert tx.__exit__.call_args.args[0] is not None
    rows.one.return_value = dict(head_floor=4, recovery_generation=0, wrap_generation=2,
                                 recovery=b"", wraps=bytes.fromhex("ff"))
    response = client.post(path, json={**body, "expected_generation": 1})
    assert response.json()["state"]["wraps"] == "ff"
    assert response.headers["cache-control"] == "no-store"
    assert client.post(path, json={**body, "ciphertext": "f"}).status_code == 422


def test_payer_key_and_identity_share_one_snapshot(peer, monkeypatch):
    client, tx = peer
    monkeypatch.setenv(data.PAYER, data.PAYER)
    tenant, user, key = uuid4(), uuid4(), uuid4()
    path = f"payments/{tenant}/payer"
    actor = "apikey:" + str(key)
    client.headers["Authorization"] = "Bearer " + data.PAYMENT
    assert client.post(path, json={"subject": actor}).status_code == 403
    client.headers["Authorization"] = "Bearer " + data.PAYER
    db = tx.__enter__.return_value
    db.scalar.return_value = "person"
    db.execute.return_value.all.return_value = [(user, "person")]
    response = client.post(path, json={"subject": actor})
    assert response.json() == dict(tenant_id=str(tenant), actor=actor, user_id=str(user), subject="person")
    assert db.scalar.call_args.args[1] == {"key": key, "tenant": tenant}
    assert db.execute.call_args.args[1] == {"tenant": tenant, "marker": "person", "id": None}
    db.execute.return_value.all.return_value = [(user, "person"), (uuid4(), "person")]
    assert client.post(path, json={"subject": actor}).status_code == 409
    db.scalar.return_value = None
    assert client.post(path, json={"subject": actor}).json()["subject"] is None


def test_webhook_scope_and_paging(peer, monkeypatch):
    client, tx = peer
    monkeypatch.setenv(data.WEBHOOK, data.WEBHOOK)
    path = "payments/webhook-settings"
    tenant = uuid4()
    client.headers["Authorization"] = "Bearer " + data.PAYMENT
    assert client.get(path).status_code == 403
    client.headers["Authorization"] = "Bearer " + data.WEBHOOK
    db = tx.__enter__.return_value
    db.execute.return_value.all.return_value = [("example",)]
    response = client.get(path, params={"tenant": str(tenant)})
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"bindings": [{"tenant_id": str(tenant), "secret": "example"}], "next_after": None}
    db.scalars.assert_not_called()
    assert db.execute.call_args.args[1] == {"tenant": tenant}
    assert client.get(path, params={"tenant": str(tenant), "after": str(tenant)}).status_code == 422
    db.execute.return_value.all.return_value = [("one",), ("two",)]
    assert client.get(path, params={"tenant": str(tenant)}).status_code == 409
    tenants = sorted(uuid4() for _ in range(65))
    db.scalars.return_value.all.return_value = tenants
    db.execute.return_value.all.return_value = []
    assert client.get(path).json() == {"bindings": [], "next_after": str(tenants[63])}
    db.scalars.return_value.all.return_value = [tenants[-1]]
    assert client.get(path, params={"after": str(tenants[63])}).json()["next_after"] is None
    assert db.scalars.call_args.args[1] == {"after": tenants[63]}


@pytest.mark.parametrize("banned", [False, True])
def test_active_ban_scopes_facts(peer, monkeypatch, banned):
    client, tx = peer
    monkeypatch.setenv(data.BANS, data.BANS)
    tenant = uuid4()
    query = dict(tenant_id=str(tenant), request_id=str(uuid4()), users=[str(uuid4())], devices=[], groups=[])
    headers = {"Authorization": "Bearer " + data.BANS, "X-Tenant-ID": str(tenant)}
    db = tx.__enter__.return_value
    db.scalar.return_value = banned
    response = client.post("user/active-ban", json=query, headers=headers)
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == dict(tenant_id=str(tenant), request_id=query["request_id"], banned=banned)
    assert db.execute.call_args.args[1] == {"tenant": str(tenant)}
    assert db.scalar.call_args.args[1] == data.BanQuery(**query).model_dump(exclude={"request_id"})


def test_active_ban_refuses_unbound_or_unavailable(peer, monkeypatch):
    client, tx = peer
    monkeypatch.setenv(data.BANS, data.BANS)
    query = dict(tenant_id=str(uuid4()), request_id=str(uuid4()), users=[], devices=[], groups=[])
    client.headers["Authorization"] = "Bearer " + data.STATUS
    path = "user/active-ban"
    assert client.post(path, json=query).status_code == 403
    client.headers["Authorization"] = "Bearer " + data.BANS
    client.headers["X-Tenant-ID"] = str(uuid4())
    assert client.post(path, json=query).status_code == 403
    client.headers["X-Tenant-ID"] = query["tenant_id"]
    assert client.post(path, json=dict(query, groups=[str(uuid4())]*17)).status_code == 422
    assert client.post(path, json=dict(query, reason="extra")).status_code == 422
    tx.__enter__.assert_not_called()
    db = tx.__enter__.return_value
    db.scalar.side_effect = [None, 0, SQLAlchemyError("private")]
    for _ in range(3):
        response = client.post(path, json=query)
        assert response.status_code == 503
        assert "private" not in response.text


def test_membership_credential_and_failure(peer, monkeypatch):
    client, tx = peer
    path = "user/group-membership"
    body = dict(tenant_id=str(uuid4()), group_id=str(uuid4()), subject="person")
    monkeypatch.setenv(data.USER_MEMBERSHIP, data.USER_MEMBERSHIP)
    client.headers["Authorization"] = "Bearer " + data.STATUS
    assert client.post(path, json=body).status_code == 403
    client.headers["Authorization"] = "Bearer " + data.USER_MEMBERSHIP
    for invalid in (dict(body, subject=" "), dict(body, subject="a\nb"), dict(body, admin=True)):
        assert client.post(path, json=invalid).status_code == 422
    tx.__enter__.assert_not_called()
    tx.__enter__.return_value.scalar.side_effect = SQLAlchemyError("private")
    assert client.post(path, json=body).status_code == 503
