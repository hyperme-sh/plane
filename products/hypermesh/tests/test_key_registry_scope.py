"""Purpose credentials and durable lease organization for scoped API keys."""
import uuid
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from conftest import internal_settle_headers
from hypermesh_service.seed import MARKETPLACE_TENANT_ID


def test_registry_credential_cannot_authorize_settlement(tmp_path, monkeypatch):
    from hypermesh_service.key_registry_auth import require_key_registry
    from hypermesh_service.internal_auth import require_internal_settle

    secret = 'a' * 64
    path = tmp_path / 'registry.token'
    path.write_text(secret)
    path.chmod(0o600)
    monkeypatch.setenv('API_KEYS_FINGERPRINT_TOKEN_FILE', str(path))
    request = Request({'type': 'http', 'headers': [(b'x-internal-token', secret.encode())]})
    require_key_registry(request)
    with pytest.raises(HTTPException) as refused:
        require_internal_settle(request)
    assert refused.value.status_code == 401


@pytest.mark.asyncio
async def test_registry_protocol_refuses_broad_token_and_unsafe_file(http_client, tmp_path, monkeypatch):
    secret = 'b' * 64
    path = tmp_path / 'registry.token'
    path.write_text(secret)
    path.chmod(0o600)
    monkeypatch.setenv('API_KEYS_FINGERPRINT_TOKEN_FILE', str(path))
    url = '/api/v1/hypermesh/internal/key-registry-capabilities'
    wrong = await http_client.get(url, headers=internal_settle_headers(MARKETPLACE_TENANT_ID))
    assert wrong.status_code == 401
    headers = {'X-Tenant-ID': str(MARKETPLACE_TENANT_ID), 'X-Internal-Token': secret}
    good = await http_client.get(url, headers=headers)
    assert good.status_code == 200 and good.json() == {'api_key_registry_version': 1}
    minted = await http_client.post('/api/v1/hypermesh/internal/renter-key-fingerprints',
        headers=headers, json={'fingerprint': 'c' * 64})
    assert minted.status_code == 201
    path.chmod(0o644)
    unsafe = await http_client.get(url, headers=headers)
    assert unsafe.status_code == 503


def test_sql_lease_organization_survives_reload():
    from hypermesh_service.models import HypermeshLease
    from hypermesh_service.persist import _sql_row, _lease_from_row

    organization = uuid.uuid4()
    payload = {'id': uuid.uuid4(), 'tenant_id': MARKETPLACE_TENANT_ID,
        'kind': 'p1_hardware', 'status': 'offered', 'renter_user_id': uuid.uuid4(),
        'renter_organization_id': organization, 'class_id': 'agx-large',
        'reserved_hours': 1, 'created_at': datetime.now(UTC), 'purpose': 'renter',
        'self_use': False, 'protection_policy_version': 1, 'protection_requirements': [],
        'payment_test_credit_available': False}
    row = _sql_row('leases', payload)
    assert row['renter_organization_id'] == organization
    assert HypermeshLease(**row).renter_organization_id == organization
    assert _lease_from_row(row).renter_organization_id == organization
    row.pop('renter_organization_id')
    assert _lease_from_row(row).renter_organization_id is None


def test_ticket_refresh_hydrates_verified_organization_from_same_persisted_snapshot():
    from datetime import timedelta
    from hypermesh_service.domain.models import Lease,IssuedTicket
    from hypermesh_service.persist import MemoryPersistSession
    from hypermesh_service.store import HypermeshStore
    database=MemoryPersistSession()
    reader=HypermeshStore(database)
    writer=HypermeshStore(database)
    organization,lease_id=uuid.uuid4(),uuid.uuid4()
    lease=Lease(id=lease_id,tenant_id=MARKETPLACE_TENANT_ID,kind='p1_hardware',status='active',
        renter_user_id=uuid.uuid4(),renter_organization_id=organization,class_id='agx-large',reserved_hours=1,created_at=datetime.now(UTC))
    writer.leases_for(MARKETPLACE_TENANT_ID)[lease_id]=lease
    writer.tickets_for(MARKETPLACE_TENANT_ID)[lease_id]=IssuedTicket(lease_id=lease_id,
        device_id=uuid.uuid4(),assigned_gateway_id=uuid.uuid4(),client_address='10.77.0.2/32',
        status='active',exp=datetime.now(UTC)+timedelta(hours=1),ticket='hm1.isolated.fixture')
    assert lease_id not in reader.leases_for(MARKETPLACE_TENANT_ID)
    reader.reload_gateway_tickets(MARKETPLACE_TENANT_ID)
    assert lease_id in reader.tickets_for(MARKETPLACE_TENANT_ID)
    assert reader.leases_for(MARKETPLACE_TENANT_ID)[lease_id].renter_organization_id==organization
