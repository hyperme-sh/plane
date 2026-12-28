import hashlib
from unittest.mock import MagicMock
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from hypermesh_service import machine_state as ms


def test_machine_state_scope_conflict_and_revocation(monkeypatch):
    app = FastAPI()
    app.include_router(ms.router)
    app.state.hm_persist = MagicMock()
    engine = app.state.hm_persist.engine
    db = engine.begin.return_value.__enter__.return_value
    tenant, device = str(uuid4()), str(uuid4())
    url = f"/hypermesh/internal/aiuditor/{tenant}/machines"
    token = hashlib.sha256(b"fixture-machine").hexdigest()
    monkeypatch.setenv(ms.MACHINE_STATE, token)
    monkeypatch.setenv("PLANE_AIUDITOR_MACHINE_TENANT", tenant)
    with TestClient(app) as client:
        assert client.get(url, params={"device": device}).status_code == 403
        client.headers.update({"Authorization": "Bearer " + token, "X-Tenant-ID": str(uuid4())})
        assert client.get(url, params={"device": device}).status_code == 403
        engine.begin.assert_not_called()
        client.headers["X-Tenant-ID"] = tenant
        db.execute.return_value.one_or_none.return_value = None
        assert client.get(url, params={"device": device}).json() == {"revision": 0}
        change = dict(revision=0, registration_id=device, state=dict(
            public_key="a"*43+"=", created_at=1, tokens=[], nonces=[]))
        db.scalar.return_value = 1
        assert client.put(url, params={"device": device}, json=change).json() == {"revision": 1}
        assert "ON CONFLICT DO NOTHING" in str(db.scalar.call_args.args[0])
        db.scalar.return_value = None
        change["revision"] = 1
        assert client.put(url, params={"device": device}, json=change).status_code == 409
        assert "AND NOT revoked" in str(db.scalar.call_args.args[0])
        change["state"]["tokens"] = [["plaintext", 2]]
        assert client.put(url, params={"device": device}, json=change).status_code == 422
        db.scalar.return_value = uuid4()
        assert client.post(url+"/revoke", params={"registration": device, "device": device}).status_code == 404
        assert client.post(url+"/revoke", params={"device": device}).json() == {"revoked": True}
