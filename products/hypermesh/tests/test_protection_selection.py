"""Optional protection must never turn into an ordinary paid placement."""

import uuid
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from hypermesh_service.domain.models import LeaseCreate, LeaseKind, ProtectionMode
from hypermesh_service.leases import pick_device, pick_device_with_grace
from hypermesh_service.seed import MARKETPLACE_TENANT_ID
from hypermesh_service.store import new_seeded_store
from test_renter_host_chooser import _mark_seed


@pytest.mark.parametrize("modes", [["physical_memory"], ["confidential_execution"], ["physical_memory", "confidential_execution"]])
@pytest.mark.parametrize("kind", [LeaseKind.P1_HARDWARE, LeaseKind.P2_LOADED_MODEL])
async def test_required_protection_rejected_for_auto_and_bound_selection(modes, kind):
    store = new_seeded_store()
    fields = {"class_id": "agx-large"} if kind is LeaseKind.P1_HARDWARE else {"catalog_id": "llama-3.1-8b-q4"}
    for device_id in [None, next(iter(store.devices_for(MARKETPLACE_TENANT_ID)))]:
        body = LeaseCreate(request_id=uuid.uuid4(), kind=kind, device_id=device_id, protection_requirements=modes, **fields)
        with pytest.raises(HTTPException) as exc:
            pick_device(store, MARKETPLACE_TENANT_ID, body)
        assert exc.value.status_code == 409
        assert exc.value.detail["code"] == "protection_qualification_unavailable"
        with pytest.raises(HTTPException):
            await pick_device_with_grace(store, MARKETPLACE_TENANT_ID, body)


@pytest.mark.parametrize("modes", [["tsme"], ["physical_memory", "physical_memory"], [None], "physical_memory"])
def test_invalid_requirement_cannot_be_silently_ignored(modes):
    with pytest.raises(ValidationError):
        LeaseCreate(request_id=uuid.uuid4(), kind="p1_hardware", class_id="agx-large", protection_requirements=modes)


def test_omitted_requirement_is_ordinary_selection():
    assert LeaseCreate(request_id=uuid.uuid4(), kind="p1_hardware", class_id="agx-large").protection_requirements == []


async def test_filtered_hosts_do_not_reuse_ordinary_cache(http_client, tenant_headers, app):
    _mark_seed(app)
    ordinary = await http_client.get("/api/v1/hypermesh/renter/hosts", headers=tenant_headers)
    assert ordinary.status_code == 200
    assert ordinary.json()[0]["qualified_protection_modes"] == []
    for mode in ProtectionMode:
        filtered = await http_client.get("/api/v1/hypermesh/renter/hosts", headers=tenant_headers, params={"protection_requirements": str(mode)})
        assert filtered.status_code == 200
        assert filtered.json() == []
    invalid = await http_client.get("/api/v1/hypermesh/renter/hosts", headers=tenant_headers, params={"protection_requirements": "typo"})
    assert invalid.status_code == 422


async def test_protected_checkout_has_no_payment_or_job_side_effects(http_client, tenant_headers, app, payment_client, contract_client):
    before_leases = dict(app.state.hm_store.leases_for(MARKETPLACE_TENANT_ID))
    before_jobs = dict(app.state.hm_store.jobs_for(MARKETPLACE_TENANT_ID))
    response = await http_client.post("/api/v1/hypermesh/leases", headers=tenant_headers, json={"request_id": str(uuid.uuid4()), "kind": "p1_hardware", "class_id": "agx-large", "protection_requirements": ["physical_memory", "confidential_execution"]})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "protection_qualification_unavailable"
    assert payment_client.calls == []
    assert contract_client.calls == []
    assert dict(app.state.hm_store.leases_for(MARKETPLACE_TENANT_ID)) == before_leases
    assert dict(app.state.hm_store.jobs_for(MARKETPLACE_TENANT_ID)) == before_jobs
