from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service import stream_reservations as api

ROOT = "/hypermesh/internal/storage/streams/"


def client_for(monkeypatch, tenant, engine):
    app = FastAPI()
    app.include_router(api.router)
    app.state.hm_persist = SimpleNamespace(engine=engine)
    secret = uuid4().hex
    monkeypatch.setenv(api.STREAMS, secret)
    monkeypatch.setenv("PLANE_STORAGE_STREAM_TENANT_ID", tenant)
    return TestClient(app, headers={"Authorization": "Bearer " + secret, "X-Tenant-ID": tenant})


def test_stream_scope_and_commit(monkeypatch):
    tenant = str(uuid4())
    engine = MagicMock()
    body = dict(tenant_id=tenant, controller_id=str(uuid4()), reservation_id=str(uuid4()), pending_only=True)
    with client_for(monkeypatch, tenant, engine) as client:
        path = ROOT + "close"
        assert client.post(path, json=body, headers={"Authorization": "Bearer wrong"}).status_code == 403
        other = str(uuid4())
        assert client.post(path, json=dict(body, tenant_id=other), headers={"X-Tenant-ID": other}).status_code == 403
        assert client.post(path, json=body, headers={"X-Tenant-ID": other}).status_code == 403
        assert client.post(path, json=dict(body, pending_only=1)).status_code == 422
        assert client.post(path, json=dict(body, controller_id="0"*32)).status_code == 422
        engine.begin.assert_not_called()
        engine.begin.return_value.__exit__.side_effect = SQLAlchemyError("private")
        response = client.post(path, json=body)
        assert response.status_code == 503 and "private" not in response.text


@pytest.mark.parametrize("bad", [
    {"source_ip": "fe80::1%eth0"}, {"room": " "}, {"action": "admin"}, {"expires_at": True},
    {"principal": ""}, {"token": "raw"}, {"reservation_id": "0"*32}, {"token_hash": "invalid"},
])
def test_reject_bad_stream_inputs(monkeypatch, bad):
    tenant = str(uuid4())
    engine = MagicMock()
    body = dict(tenant_id=tenant, controller_id=str(uuid4()), generation=str(uuid4()), reservation_id=str(uuid4()),
                room="room", principal="person", action="read", token_hash="1"*64,
                expires_at=100, source_ip="192.0.2.1")
    with client_for(monkeypatch, tenant, engine) as client:
        assert client.post(ROOT + "reserve", json=body | bad).status_code == 422
        engine.begin.assert_not_called()
