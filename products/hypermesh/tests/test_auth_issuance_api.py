from unittest.mock import MagicMock
from uuid import NAMESPACE_URL, uuid5

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hypermesh_service.auth_issuance import router

URL = "/api/v1/hypermesh/internal/auth/issuances"
TENANT = "00000000-0000-4000-8000-000000009501"
DIGEST = "a" * 64
TOKEN = {"Authorization": "Bearer unit-issuer"}
LOGIN = {"event_type": "auth.login.success.v1", "payload": {"subject": "person", "tenant_id": TENANT}}
ISSUED = {"event_type": "auth.token.issued.v1", "payload": {
    "subject": "person", "grant_type": "refresh_token", "client_id": "unit-client",
}}
BODY = {"tenant_id": TENANT, "token_sha256": DIGEST, "events": [LOGIN, ISSUED]}


@pytest.fixture
def endpoint(monkeypatch):
    monkeypatch.setenv("PLANE_AUTH_ISSUANCE_TOKEN", "unit-issuer")
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.state.hm_persist = MagicMock()
    with TestClient(app) as client:
        yield client, app.state.hm_persist.engine


def test_atomic_pair(endpoint):
    client, engine = endpoint
    response = client.post(URL, headers=TOKEN, json=BODY)
    assert response.status_code == 200
    operation = uuid5(NAMESPACE_URL, f"auth-service:{TENANT}:{DIGEST}")
    assert response.json() == {
        "issuance_id": str(operation),
        "event_ids": [str(uuid5(operation, e["event_type"])) for e in BODY["events"]],
    }
    engine.begin.assert_called_once()
    transaction = engine.begin.return_value
    assert transaction.__enter__.return_value.scalar.call_count == 3
    transaction.__exit__.assert_called_once_with(None, None, None)


def test_conflicting_second_event_aborts_transaction(endpoint):
    client, engine = endpoint
    transaction = engine.begin.return_value
    transaction.__enter__.return_value.scalar.side_effect = [1, 1, None, {"payload": {}}]
    assert client.post(URL, headers=TOKEN, json=BODY).status_code == 409
    assert transaction.__exit__.call_args.args[0] is not None


def test_unscoped_digest_only(endpoint):
    client, engine = endpoint
    body = dict(BODY, tenant_id=None, events=[])
    assert client.post(URL, headers=TOKEN, json=body).json()["event_ids"] == []
    assert engine.begin.return_value.__enter__.return_value.scalar.call_count == 1


def test_denied_before_writes(endpoint, monkeypatch):
    client, engine = endpoint
    assert client.post(URL, json=BODY).status_code == 403
    for change in ({"tenant_id": None}, {"events": [LOGIN, LOGIN]}, {"token": "raw"},
                   {"token_sha256": "raw"}, {"events": []}):
        assert client.post(URL, headers=TOKEN, json={**BODY, **change}).status_code == 422
    monkeypatch.delenv("PLANE_AUTH_ISSUANCE_TOKEN")
    assert client.post(URL, headers=TOKEN, json=BODY).status_code == 503
    engine.begin.assert_not_called()


def test_readiness_checks_writer_without_issuance(endpoint):
    from sqlalchemy.exc import SQLAlchemyError

    client, engine = endpoint
    db = engine.connect.return_value.__enter__.return_value
    db.scalar.side_effect = [True, False, SQLAlchemyError("private")]
    assert client.get(URL + "/ready").status_code == 403
    for status in (204, 503, 503):
        response = client.get(URL + "/ready", headers=TOKEN)
        assert response.status_code == status
        assert "private" not in response.text
    engine.begin.assert_not_called()
