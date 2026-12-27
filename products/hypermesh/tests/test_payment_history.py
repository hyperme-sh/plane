from datetime import datetime, timezone
from secrets import token_hex
from unittest.mock import MagicMock
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.payment_history import HISTORY, router


@pytest.fixture
def peer(monkeypatch):
    tenant, token = uuid4(), token_hex(32)
    monkeypatch.setenv(HISTORY, token)
    app = FastAPI()
    app.include_router(router)
    app.state.hm_persist = MagicMock()
    db = app.state.hm_persist.engine.begin.return_value.__enter__.return_value
    row = dict(tenant_id=tenant, id=uuid4(), amount=20, status="pending", currency="usd",
               payment_type="usdc", scope="lease", created_at=datetime.now(timezone.utc),
               metadata={"actor_sub": "owner", "private": "omitted"})
    db.scalar.return_value = 1
    db.execute.return_value.mappings.return_value.all.return_value = [row]
    with TestClient(app) as client:
        client.headers["Authorization"] = "Bearer " + token
        yield client, f"/hypermesh/internal/payments/{tenant}/history", db, row


def test_scoped_snapshot_and_projection(peer):
    client, path, db, row = peer
    response = client.post(path, json={"subject": "owner", "limit": 3})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert "omitted" not in response.text
    for call in (db.scalar.call_args, db.execute.call_args):
        sql, params = call.args
        assert "tenant_id=:tenant" in str(sql) and "metadata->>'actor_sub'=:subject" in str(sql)
        assert params["tenant"] == row["tenant_id"] and params["subject"] == "owner"
    assert "REPEATABLE READ, READ ONLY" in str(db.execute.call_args_list[0].args[0])
    assert client.post(path, json={"subject": "other"}).status_code == 503


def test_detail_does_not_disclose_absence_or_foreign_owner(peer):
    client, path, db, row = peer
    db.execute.return_value.mappings.return_value.all.return_value = []
    path += "?billing_id=" + str(row["id"])
    response = client.post(path, json={"subject": "owner"})
    assert response.json()["items"] == [] and response.json()["total"] == 0
    assert db.execute.call_args.args[1]["billing"] == row["id"]
    db.execute.side_effect = SQLAlchemyError("private")
    assert client.post(path, json={"subject": "owner"}).status_code == 503
    assert client.post(path, json={"subject": "owner"}, headers={"Authorization": "Bearer wrong"}).status_code == 403
