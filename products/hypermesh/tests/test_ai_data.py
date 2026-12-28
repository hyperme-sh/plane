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


def test_ai_inbox_token_stays_on_plane(monkeypatch):
    from hypermesh_service.owner_event_relay import start_ai_relay

    monkeypatch.delenv("AI_EVENTS_PRODUCER_TOKEN", raising=False)
    monkeypatch.setenv("PLANE_AI_EVENTS_TOKEN", "inbox-only")
    monkeypatch.delenv("AI_EVENTS_INGEST_URL", raising=False)
    monkeypatch.setenv("HYPERMESH_EVENTS_INGEST_URL", "https://events.invalid/events")
    assert start_ai_relay("db", None, blocked=None, engine=None) is None
    monkeypatch.setenv("AI_EVENTS_INGEST_URL", "https://other.invalid/events")
    assert start_ai_relay("db", None, blocked=None, engine=None) is None
