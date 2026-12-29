"""Only the scoped ACL verifier may read or confirm a complete protected domain."""
from unittest.mock import MagicMock
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service import credential_source as api


@pytest.fixture
def peer(monkeypatch):
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = MagicMock()
    monkeypatch.setattr(api, "time", lambda: 101)
    body = {"tenant": str(uuid4()), "source": str(uuid4()), "evaluatedAt": 101}
    monkeypatch.setenv(api.SOURCE_ACCESS_ENV, "verifier")
    monkeypatch.setenv("PLANE_ACL_CREDENTIAL_TENANT_ID", body["tenant"])
    monkeypatch.setenv("PLANE_ACL_CREDENTIAL_SOURCE_ID", body["source"])
    with TestClient(app, base_url="https://plane.example/hypermesh/internal/acl/credential-source/") as client:
        client.headers["Authorization"] = "Bearer verifier"
        yield client, body, app.state.hm_persist.engine


@pytest.mark.parametrize("operation", ["read", "observe"])
def test_require_bound_service_and_exact_domain(peer, operation, monkeypatch):
    client, body, engine = peer
    if operation == "observe":
        body.update(authorityDigest="0" * 64, heads={"account": 0})
    for field in ("tenant", "source"):
        assert client.post(operation, json=body | {field: str(uuid4())}).status_code == 403
    assert client.post(operation, json=body | {"principal": "filter"}).status_code == 422
    assert client.post(operation, json=body | {"evaluatedAt": 100}).status_code == 409
    assert client.post(operation, json=body | {"evaluatedAt": True}).status_code == 422
    assert client.post(operation, json=body, headers={"Authorization": "Bearer other"}).status_code == 403
    duplicate = [("Authorization", "Bearer verifier")] * 2
    assert client.post(operation, json=body, headers=duplicate).status_code == 403
    for setting in ("PLANE_ACL_KEYRING_TOKEN", "PLANE_STORAGE_READ_TOKEN"):
        monkeypatch.setenv(setting, "verifier")
        assert client.post(operation, json=body).status_code == 503
        monkeypatch.delenv(setting)
    monkeypatch.delenv("PLANE_ACL_CREDENTIAL_SOURCE_ID")
    assert client.post(operation, json=body).status_code == 503
    engine.begin.assert_not_called()


def test_refuse_partial_snapshot_and_rollback(peer):
    client, body, engine = peer
    tx = engine.begin.return_value
    db = tx.__enter__.return_value
    db.scalar.return_value = None
    assert client.post("read", json=body).status_code == 409
    db.scalar.return_value = bytes(32)
    for counts in (
        (0, 0, None, None, None), (65, 0, 100, 100, 10), (1, api.MAX_ENTRIES + 1, 100, 100, 10),
        (1, 1, api.MAX_BYTES + 1, 100, 10), (1, 1, 1000000, api.MAX_RECORD + 1, 10),
    ):
        db.execute.return_value.one.return_value = counts
        assert client.post("read", json=body).status_code == 409
    db.scalar.side_effect = SQLAlchemyError("private")
    reply = client.post("read", json=body)
    assert reply.status_code == 503 and "private" not in reply.text
    assert tx.__exit__.call_args.args[0] is not None


@pytest.mark.parametrize("revision,row", [(2, b"gap"), (1, api.FORK + b"conflicting rotation")])
def test_missing_revision_and_frozen_history_rejected(peer, revision, row):
    client, body, engine = peer
    db = engine.begin.return_value.__enter__.return_value
    accounts = {"person": (b"genesis", [row], 0)}
    db.scalar.return_value = api.authority_digest(accounts)
    counts = MagicMock()
    counts.one.return_value = (1, 1, 100, 50, 6)
    db.execute.side_effect = [None, None, counts, [("person", b"genesis", 0)], [("person", revision, row)]]
    assert client.post("read", json=body).status_code == 409


def test_observation_requires_all_verified_heads_and_matching_time(peer, monkeypatch):
    client, body, engine = peer
    accounts = {"person": (b"genesis", [b"rotation"], 1), "peer": (b"genesis2", [], None)}
    monkeypatch.setattr(api, "snapshot", lambda *_: accounts)
    digest = api.authority_digest(accounts)
    db = engine.begin.return_value.__enter__.return_value
    db.scalar.return_value = digest
    for heads in ({"person": 1}, {"person": 0, "peer": 0}, {"person": 1, "peer": 1}):
        assert client.post("observe", json=body | {"authorityDigest": digest.hex(), "heads": heads}).status_code == 409
    clock = iter([101, 102])
    monkeypatch.setattr(api, "time", lambda: next(clock))
    assert client.post("read", json=body).status_code == 409


@pytest.mark.parametrize("operation", ["read", "observe"])
@pytest.mark.parametrize("start,finish,returned,status", [
    (100, 101, 102, 409), (101, 105, 109, 200), (102, 110, 110, 409), (110, 110, 110, 409),
])
def test_squad_decision(peer, operation, monkeypatch, start, finish, returned, status):
    client, body, engine = peer
    accounts = {"person": (b"genesis", [], 0)}
    monkeypatch.setattr(api, "snapshot", lambda *_: accounts)
    digest = api.authority_digest(accounts)
    engine.begin.return_value.__enter__.return_value.scalar.return_value = digest
    body.update(deadline=110)
    if operation == "observe":
        body.update(authorityDigest=digest.hex(), heads={"person": 0})
        returned = 111  # A successful commit remains successful after expiry.
    clock = iter([start, finish, returned])
    monkeypatch.setattr(api, "time", lambda: next(clock))
    response = client.post(operation, json=body)
    assert response.status_code == status
    if status == 200:
        assert response.json()["evaluatedAt"] == 101
        assert "deadline" not in response.json()


def test_decision_window_is_bounded(peer):
    client, body, engine = peer
    for change in ({"deadline": 112}, {"evaluatedAt": 91, "deadline": 101}, {"deadline": 101}):
        assert client.post("read", json=body | change).status_code == 409
    engine.begin.assert_not_called()
