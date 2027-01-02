from secrets import token_hex
from unittest.mock import MagicMock
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service import wallet_bindings as api

PATH = "/api/v1/hypermesh/internal/user/wallet-binding"


def test_wallet_roles_and_failure(monkeypatch):
    app = FastAPI()
    app.include_router(api.router, prefix="/api/v1")
    app.state.hm_persist = MagicMock()
    engine = app.state.hm_persist.engine
    read, write = token_hex(32), token_hex(32)
    monkeypatch.setenv(api.USER_WALLET_READ, read)
    monkeypatch.setenv(api.USER_WALLET_WRITE, write)
    query = {"subject": "one"}
    command = dict(query, command_id=str(uuid4()), wallet_address="invalid")
    with TestClient(app) as client:
        def post(path, body, token):
            return client.post(path, json=body, headers={"Authorization": "Bearer " + token})

        assert post(PATH, query, write).status_code == 403
        assert post(PATH + "/bind", command, read).status_code == 403
        assert post(PATH, command, read).status_code == 422
        engine.begin.assert_not_called()
        reply = post(PATH + "/bind", dict(command, command_id=None), write)
        assert reply.json()["status"] == "rejected"
        assert reply.headers["cache-control"] == "no-store"
        engine.begin.side_effect = SQLAlchemyError("private")
        for response in (post(PATH, query, read), post(PATH + "/bind", command, write)):
            assert response.status_code == 503 and "private" not in response.text
