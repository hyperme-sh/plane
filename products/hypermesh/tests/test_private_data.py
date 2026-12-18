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
