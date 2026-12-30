"""Self-use retains renter authority and placement while creating no money."""
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from conftest import DEFAULT_RENTER_SUB, agent_headers, enroll_seed_secret, tenant_session_headers
from host_fixture import FYBER_AGX_DEVICE_ID, FYBER_HOST_ORG_ID
from hypermesh_service import self_use
from hypermesh_service.domain.models import Lease, LeaseStatus, SellState
from hypermesh_service.leases import renew_lease
from hypermesh_service.seed import MARKETPLACE_TENANT_ID
from test_lease_ticket import _activate

URL = '/api/v1/hypermesh/leases'


@pytest.fixture
def payment_client():
    """A payment call is a test failure, including when billing is uninstalled."""
    class NoPayments:
        calls = ()
        uncharges = ()
        async def create_lease_payment(self, **kwargs):
            pytest.fail("Organization self-use called payment creation")
        async def settle_test_credit(self, **kwargs):
            pytest.fail("Organization self-use called settlement")
        async def uncharge_undelivered(self, **kwargs):
            pytest.fail("Organization self-use called refund")
    return NoPayments()


def body(**extra):
    return {"request_id": str(uuid.uuid4()), 'kind':'p2_loaded_model', 'catalog_id':'llama-3.1-8b-q4',
            'device_id': str(FYBER_AGX_DEVICE_ID), 'purpose':'renter', 'self_use':True, **extra}


@pytest.fixture
def member_check(monkeypatch, http_client, app):
    from test_tenant_session_checkout_forward import _ready_agx
    _ready_agx(app)
    check = AsyncMock(return_value=FYBER_HOST_ORG_ID)
    monkeypatch.setattr(self_use, 'member_organization', check)
    return check


@pytest.mark.asyncio
@pytest.mark.parametrize("posture,status", [(SellState.NA, 201), (SellState.PAUSED, 409)])
async def test_ordinary_self_use_respects_host_posture(
        http_client, app, tenant_headers, payment_client, contract_client, member_check, posture, status):
    devices = app.state.hm_store.devices_for(MARKETPLACE_TENANT_ID)
    device = devices[FYBER_AGX_DEVICE_ID]
    app.state.hm_store._persist.host_privacy(MARKETPLACE_TENANT_ID, device.id, device.host_org_id, True)
    devices[device.id] = device.model_copy(update={"sell_state": posture})
    result = await http_client.post(URL, headers=tenant_headers, json=body())
    assert result.status_code == status, result.text
    assert len(contract_client.calls) == (1 if status == 201 else 0)
    assert not payment_client.calls


@pytest.mark.asyncio
async def test_self_use_starts_once_without_payment_and_retains_owner_contract(
        http_client, app, tenant_headers, payment_client, contract_client, member_check):
    request = body(request_id=str(uuid.uuid4()), contract_meters=['token_digest_count'])
    first = await http_client.post(URL, headers=tenant_headers, json=request)
    assert first.status_code == 201, first.text
    lease = first.json()
    assert lease['self_use'] and lease['status'] == 'starting'
    assert lease['gross_cents'] == 0 and lease['payment_amount_atoms'] == 0
    assert lease['billing_record_id'] is None and not lease['payment_test_credit_available']
    assert not payment_client.calls
    assert len(contract_client.calls) == 1
    assert contract_client.calls[0]['meters'] == ['token_digest_count']
    assert contract_client.calls[0]['renter_subject'] == DEFAULT_RENTER_SUB
    assert contract_client.calls[0]['reserved_hours'] == 1
    again = await http_client.post(URL, headers=tenant_headers, json=request)
    assert again.status_code == 201 and again.json()['id'] == lease['id']
    assert len(contract_client.calls) == 1 and not payment_client.calls
    store = app.state.hm_store
    assert sum(j.kind.value == 'lease_start' for j in store.jobs_for(MARKETPLACE_TENANT_ID).values()) == 1
    secret = await enroll_seed_secret(http_client, tenant_headers)
    await _activate(http_client, tenant_headers, lease['id'], agent_headers(tenant_headers, secret))
    saved = store.leases_for(MARKETPLACE_TENANT_ID)[uuid.UUID(lease['id'])]
    assert saved.contract_id and saved.contract_until
    assert saved.processing_fee_policy is None
    assert saved.self_use is True
    assert saved.usage.token_count == 0
    with pytest.raises(HTTPException) as refused:
        renew_lease(store, MARKETPLACE_TENANT_ID, saved.id, reserved_hours=1)
    assert refused.value.status_code == 409 and 'Self-use' in refused.value.detail
    # Normal close runs host-stop and lifecycle accounting without touching money.
    from hypermesh_service.leases import _complete_lease_window
    completed = await _complete_lease_window(store, saved, payment=payment_client)
    assert completed.status == LeaseStatus.ENDED
    assert not payment_client.calls
    assert not hasattr(store, "payouts_for")


@pytest.mark.asyncio
@pytest.mark.parametrize('change', [{'reserved_hours':2}, {'device_id':None}, {'purpose':'ir'}, {'self_use':'true'}])
async def test_limits_are_rejected_before_any_remote_call(http_client, tenant_headers, payment_client, contract_client, change):
    response = await http_client.post(URL, headers=tenant_headers, json=body(**change))
    assert response.status_code == 422, response.text
    assert not payment_client.calls and not contract_client.calls


@pytest.mark.asyncio
async def test_unverified_member_and_other_organization_are_denied(http_client, tenant_headers, member_check, payment_client, contract_client):
    member_check.side_effect = HTTPException(403, 'Not a verified member')
    response = await http_client.post(URL, headers=tenant_headers, json=body())
    assert response.status_code == 403
    member_check.side_effect = None
    member_check.return_value = uuid.uuid4()
    response = await http_client.post(URL, headers=tenant_headers, json=body())
    assert response.status_code == 403
    assert not payment_client.calls and not contract_client.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("held_status", ["offered", "paid", "starting", "active", "suspended"])
async def test_self_use_does_not_preempt_a_paid_lease(http_client, app, tenant_headers, member_check, contract_client, payment_client, held_status):
    now = datetime.now(UTC)
    paid = Lease(id=uuid.uuid4(), tenant_id=MARKETPLACE_TENANT_ID, device_id=FYBER_AGX_DEVICE_ID,
        renter_user_id=uuid.uuid4(), class_id='agx-large', kind='p1_hardware', status=held_status,
        reserved_hours=1, created_at=now, activated_at=now, billing_record_id=uuid.uuid4(), gross_cents=100)
    store = app.state.hm_store
    store.leases_for(MARKETPLACE_TENANT_ID)[paid.id] = paid
    before = len(store.jobs_for(MARKETPLACE_TENANT_ID))
    response = await http_client.post(URL, headers=tenant_headers, json=body())
    assert response.status_code in (409, 422, 503), response.text
    assert store.leases_for(MARKETPLACE_TENANT_ID)[paid.id] == paid
    assert len(store.jobs_for(MARKETPLACE_TENANT_ID)) == before
    assert not payment_client.calls and not contract_client.calls


@pytest.mark.asyncio
async def test_owner_expiry_is_required_and_cannot_be_bypassed(http_client, tenant_headers, member_check, payment_client, contract_client, monkeypatch):
    monkeypatch.setattr(contract_client, 'take_acknowledged_until', lambda _: None)
    response = await http_client.post(URL, headers=tenant_headers, json=body())
    assert response.status_code == 503, response.text
    assert not payment_client.calls


@pytest.mark.asyncio
async def test_support_permissions_do_not_grant_self_use(http_client, member_check, payment_client):
    from api.infrastructure.security.api_key_exchange_jwt import mint_api_key_session_jwt
    from hypermesh_service.service_user_map import bind_service_user
    key = uuid.uuid4()
    bind_service_user(key, uuid.uuid4())
    token = mint_api_key_session_jwt(key_record_id=key, tenant_id=MARKETPLACE_TENANT_ID, scopes=[], purpose='service')
    response = await http_client.post(URL, headers={'X-Tenant-ID':str(MARKETPLACE_TENANT_ID), 'Authorization':f'Bearer {token}'}, json=body())
    assert response.status_code == 403, response.text
    member_check.assert_not_awaited()
    assert not payment_client.calls


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['tunnel', 'enqueue'])
async def test_background_recovers_committed_start_after_error_and_replica_restart(
        http_client, app, tenant_headers, member_check, payment_client, monkeypatch, failure):
    from hypermesh_service import leases
    from hypermesh_service.lease_heartbeat_loss import fail_offline_leases
    from hypermesh_service.store import HypermeshStore
    name = 'allocate_tunnel' if failure == 'tunnel' else '_enqueue_lease_start'
    original = getattr(leases, name)
    def unavailable(*args, **kwargs):
        raise RuntimeError('temporary start failure')
    monkeypatch.setattr(leases, name, unavailable)
    # No request ID: even an abandoned client must not strand host capacity.
    response = await http_client.post(URL, headers=tenant_headers, json=body())
    assert response.status_code == 503, response.text
    saved = next(l for l in app.state.hm_store.leases_for(MARKETPLACE_TENANT_ID).values() if l.self_use)
    assert saved.status == (LeaseStatus.PAID if failure == 'tunnel' else LeaseStatus.STARTING)
    monkeypatch.setattr(leases, name, original)
    reader = HypermeshStore(app.state.hm_store._persist)
    await fail_offline_leases(reader, payment_client)
    current = reader.leases_for(MARKETPLACE_TENANT_ID)[saved.id]
    assert current.status == LeaseStatus.STARTING
    jobs = [j for j in reader.jobs_for(MARKETPLACE_TENANT_ID).values() if j.lease_id == saved.id and j.kind.value == 'lease_start']
    assert len(jobs) == 1
    await fail_offline_leases(reader, payment_client)
    assert len([j for j in reader.jobs_for(MARKETPLACE_TENANT_ID).values() if j.lease_id == saved.id and j.kind.value == 'lease_start']) == 1
    assert not payment_client.calls


@pytest.mark.asyncio
async def test_abandoned_unstarted_self_use_expires_without_payment(
        http_client, app, tenant_headers, member_check, payment_client, monkeypatch):
    from hypermesh_service import leases
    from hypermesh_service.lease_heartbeat_loss import fail_offline_leases
    from hypermesh_service.store import HypermeshStore
    def unavailable(*args, **kwargs):
        raise RuntimeError('tunnel unavailable')
    monkeypatch.setattr(leases, 'allocate_tunnel', unavailable)
    response = await http_client.post(URL, headers=tenant_headers, json=body())
    assert response.status_code == 503
    saved = next(l for l in app.state.hm_store.leases_for(MARKETPLACE_TENANT_ID).values() if l.self_use)
    reader = HypermeshStore(app.state.hm_store._persist)
    await fail_offline_leases(reader, payment_client, now=saved.created_at+timedelta(hours=1, seconds=1))
    current = reader.leases_for(MARKETPLACE_TENANT_ID)[saved.id]
    assert current.status == LeaseStatus.FAILED
    assert not payment_client.calls
    assert reader.active_lease_on_device(MARKETPLACE_TENANT_ID, FYBER_AGX_DEVICE_ID) is None


def test_membership_openapi_requires_bearer_auth(app):
    import json
    from pathlib import Path
    owning = app.openapi()
    # The extracted owner publishes its own OpenAPI; the monorepo SDK is absent.
    for spec in (owning,):
        for path, method in (("/api/v1/hypermesh/self-use-members", "get"),
                ("/api/v1/hypermesh/self-use-members/{member_subject}", "put"),
                ("/api/v1/hypermesh/self-use-members/{member_subject}", "delete")):
            operation = spec["paths"][path][method]
            assert operation["security"] == [{"BearerAuth": []}]
            assert "Verified host-owner tenant-session required" in operation["description"]


@pytest.mark.asyncio
async def test_lost_self_use_contract_uses_configured_authority_on_sweep(
        http_client, app, tenant_headers, member_check, monkeypatch):
    from hypermesh_service import self_use_contract, lease_reconciliation
    from hypermesh_service.contract_client import FakeContractClient
    authority = FakeContractClient()
    monkeypatch.setattr(self_use_contract, 'configured_authority', lambda: authority)
    original = authority.fulfill
    async def lost(**kwargs):
        await original(**kwargs)
        raise RuntimeError('lost self-use response')
    with monkeypatch.context() as patch:
        patch.setattr(authority, 'fulfill', lost)
        response = await http_client.post(URL, headers=tenant_headers, json=body())
        assert response.status_code >= 500
    store = app.state.hm_store
    lease, = store.leases_for(MARKETPLACE_TENANT_ID).values()
    assert lease.creation_intent['state'] == 'pending'
    await lease_reconciliation.sweep_once(store, app.state.payment_client, app.state.contract_client)
    assert store.leases_for(lease.tenant_id)[lease.id].status is LeaseStatus.STARTING
    assert len(authority.calls) == 2
    assert authority.calls[0] == authority.calls[1]
    assert app.state.contract_client.calls == []
