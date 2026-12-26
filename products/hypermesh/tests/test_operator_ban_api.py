from unittest.mock import Mock
from uuid import UUID, uuid4

from controlplane_identity.security.tenant_session_jwt import mint_tenant_session_jwt
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service import operator_ban_api as api
from hypermesh_service.data_credentials import BANS

PATH = "/api/v1/hypermesh/internal/user/bans"


@pytest.fixture
def peer(monkeypatch):
    tenant = uuid4()
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")
    app.state.hm_persist = Mock()
    store = Mock()
    monkeypatch.setattr(api, "operator_bans", store)
    monkeypatch.setenv(api.BAN_WRITE, "write-test")
    monkeypatch.setenv(BANS, "read-test")
    with TestClient(app) as client:
        client.headers.update({
            "Authorization": "Bearer write-test",
            "X-Tenant-ID": str(tenant),
            "X-Operator-Session": mint_tenant_session_jwt(
                claims={"sub": "operator", "azp": "hypermesh-native"}, tenant_id=tenant),
        })
        yield client, store, dict(tenant_id=str(tenant), reason="case",
                                 subject_id=str(uuid4()), subject_kind="device")


def test_signed_create_and_lift(peer):
    client, store, body = peer
    ban = uuid4()
    store.create_ban.return_value = {"id": ban}
    response = client.post(PATH, json=body)
    assert response.json() == {"id": str(ban)}
    assert response.headers["cache-control"] == "no-store"
    store.create_ban.assert_called_once_with(
        client.app.state.hm_persist.engine, UUID(body["tenant_id"]), "operator", "case",
        "device", UUID(body["subject_id"]), None)
    store.lift_ban.return_value = {"id": ban}
    assert client.post(f"{PATH}/{ban}/lift", json=dict(
        tenant_id=body["tenant_id"], reason="lift")).status_code == 200
    store.lift_ban.assert_called_once_with(
        client.app.state.hm_persist.engine, UUID(body["tenant_id"]), "operator", "lift", ban)


def test_operator_credentials_and_tenant_are_independent(peer, monkeypatch):
    client, store, body = peer
    for headers in ({"Authorization": "Bearer read-test"}, {"X-Operator-Session": "invalid"},
                    {"X-Tenant-ID": str(uuid4())},
                    [("X-Operator-Session", client.headers["X-Operator-Session"])] * 2):
        assert client.post(PATH, headers=headers, json=body).status_code == 403
    other = str(uuid4())
    assert client.post(PATH, headers={"X-Tenant-ID": other},
                       json=dict(body, tenant_id=other)).status_code == 403
    for extra in ({"actor": "admin"}, {"reason": " "}, {"subject_kind": "unknown"}):
        assert client.post(PATH, json=dict(body, **extra)).status_code == 422
    monkeypatch.delenv(api.BAN_WRITE)
    assert client.post(PATH, json=body).status_code == 503
    store.create_ban.assert_not_called()


def test_operator_failures(peer):
    client, store, body = peer
    store.create_ban.side_effect = PermissionError
    assert client.post(PATH, json=body).status_code == 403
    store.create_ban.side_effect = SQLAlchemyError("sensitive")
    response = client.post(PATH, json=body)
    assert response.status_code == 503 and "sensitive" not in response.text
    store.lift_ban.side_effect = LookupError
    assert client.post(f"{PATH}/{uuid4()}/lift", json=dict(
        tenant_id=body["tenant_id"], reason="lift")).status_code == 404
