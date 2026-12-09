"""Wire contracts for the payment owner's lease delivery reads."""

import uuid
from datetime import UTC, datetime

import httpx
import pytest
from fastapi import FastAPI

from hypermesh_service import billing_api
from hypermesh_service.delivery_evidence import LeaseDeliveryEvidence


@pytest.mark.parametrize("route", ["delivery", "lease"])
async def test_billing_owner_returns_delivery_facts(monkeypatch, route):
    lease_id, billing_record_id = uuid.uuid4(), uuid.uuid4()
    activated_at = datetime.now(UTC)
    facts = LeaseDeliveryEvidence(
        lease_id=lease_id,
        billing_record_id=billing_record_id,
        activated_at=activated_at,
        lease_status="active",
    )
    monkeypatch.setattr(billing_api, "context", lambda request: (object(), uuid.uuid4()))
    monkeypatch.setattr(billing_api.repo, "load_lease_delivery", lambda *args, **kwargs: facts)
    monkeypatch.setattr(billing_api.repo, "delivery_by_lease", lambda *args: facts)
    app = FastAPI()
    app.include_router(billing_api.router, prefix="/api/v1")
    body = {"lease_id": str(lease_id)}
    if route == "delivery":
        body["billing_record_id"] = str(billing_record_id)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(f"/api/v1/hypermesh/internal/billing/{route}", json=body)

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["lease_id"] == str(lease_id)
    assert result["billing_record_id"] == str(billing_record_id)
    assert datetime.fromisoformat(result["activated_at"]) == activated_at
    assert result["lease_status"] == "active"
    if route == "delivery":
        assert result["start_ready"] is None
