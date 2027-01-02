from unittest.mock import MagicMock
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from hypermesh_service import marketplace


def test_listing_credential_and_tenant(monkeypatch):
    app = FastAPI()
    app.include_router(marketplace.router)
    app.state.hm_persist = MagicMock()
    tenant = str(uuid4())
    url = f"/hypermesh/internal/marketplace/{tenant}/listings"
    check = MagicMock()
    monkeypatch.setattr(marketplace, "require_service", check)
    with TestClient(app) as client:
        assert client.get(url).status_code == 403
        client.headers["Authorization"] = "Bearer listing-test"
        assert client.get(url, headers={"X-Tenant-ID": str(uuid4())}).status_code == 403
        app.state.hm_persist.engine.begin.assert_not_called()
        client.headers["X-Tenant-ID"] = tenant
        db = app.state.hm_persist.engine.begin.return_value.__enter__.return_value
        body = {"operation_id": str(uuid4()), "seller_id": str(uuid4()),
                "listing": {"title": "item", "listing_type": "config", "price_type": "free"}}
        identifier = uuid4()
        db.scalar.side_effect = [identifier, None, identifier, None, None]
        first = client.post(url, json=body)
        assert first.status_code == 201
        assert check.call_args.args[1:] == ("svc-marketplace", "plane", "plane.marketplace.listings")
        assert first.json()["id"] == str(identifier)
        assert client.post(url, json=body).json() == first.json()
        body["listing"]["title"] = "other"
        assert client.post(url, json=body).status_code == 409
        assert sum("INSERT INTO service_outbox" in str(call.args[0])
                   for call in db.execute.call_args_list) == 1
