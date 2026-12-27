import hashlib
from uuid import uuid4
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from hypermesh_service import ai_data


def test_ai_operations_require_matching_tenant_and_distinct_producer(monkeypatch):
    app = FastAPI()
    app.include_router(ai_data.router)
    app.state.hm_persist = MagicMock()
    tenant = str(uuid4())
    url = f"/hypermesh/internal/ai/{tenant}"
    token = hashlib.sha256(b"fixture-only").hexdigest()
    monkeypatch.setenv(ai_data.AI, token)
    monkeypatch.setenv(ai_data.AI_PURCHASE, hashlib.sha256(b"purchase").hexdigest())
    with TestClient(app) as client:
        assert client.get(url + "/usage/history").status_code == 403
        client.headers["Authorization"] = "Bearer " + token
        assert client.get(url + "/usage/history").status_code == 403
        client.headers["X-Tenant-ID"] = str(uuid4())
        assert client.get(url + "/usage/summary").status_code == 403
        client.headers["X-Tenant-ID"] = tenant
        endpoint = url + f"/entitlements/{uuid4()}/{uuid4()}"
        body = {"listing_id": str(uuid4()), "license_hash": "a" * 64}
        assert client.put(endpoint, json=body).status_code == 403
        app.state.hm_persist.engine.begin.assert_not_called()
        app.state.hm_persist.engine.begin.return_value.__enter__.return_value.scalar.return_value = True
        result = client.post(endpoint, json={"license_hash": "b" * 64})
        assert result.status_code == 200
        app.state.hm_persist.engine.begin.assert_called_once()
        spec = app.openapi()["paths"]
        assert spec["/hypermesh/internal/ai/{tenant}/usage/history"]["get"]["security"] == [{ai_data.AI: []}]
