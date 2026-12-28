import base64
import hashlib
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from hypermesh_service import scoped_enrollment
from hypermesh_service import lease_reconciliation
from hypermesh_service.domain.models import Device, LeaseStatus, hash_enroll_token
from hypermesh_service.scoped_enrollment import ScopedEnrollment, enroll_scoped
from hypermesh_service.shared_capacity import SharedCapacity, authority_for, checkout_capacity, reserve_for_intent
from hypermesh_service.tunnels import next_overlay_address, wg_overlay


def test_scoped_enrollment_consumes_only_exact_alias_and_replays_committed_verifier(monkeypatch):
    token = 'fixture-token'
    tenant, device_id = uuid4(), uuid4()
    row = Device(
        id=device_id, tenant_id=tenant, host_org_id=uuid4(), class_id='agx-large', serial='managed-fleet:lab-one',
        path_a={'sku': 'Lab', 'vendor': 'Fixture', 'module': 'Fixture', 'identity': 'fixture'},
        created_at=datetime.now(UTC), enroll_token_hash=hash_enroll_token(token),
    )
    request = ScopedEnrollment(
        host_name='lab-one', wg_public_key=base64.b64encode(b'a' * 32).decode(), enroll_token=token,
        device_secret_sha256=hashlib.sha256(b'fixture-secret').hexdigest(), credential_prefix='abcdefgh',
    )
    events = []
    monkeypatch.setattr(scoped_enrollment, 'enqueue_projection_event', lambda *args: events.append(args[-1]))
    monkeypatch.setenv('HYPERMESH_MANAGED_FLEET_BINDING', json.dumps({
        'tenant_id': str(tenant), 'host_org_id': str(row.host_org_id), 'aliases': ['lab-one'], 'shared_aliases': [],
    }))

    class Session:
        def __enter__(self):
            self.results = iter([row, None])
            return self

        def __exit__(self, *args):
            return False

        def execute(self, *args):
            pass

        def scalar(self, *args):
            return next(self.results)

        def commit(self):
            pass

    with pytest.raises(HTTPException) as wrong_alias:
        enroll_scoped(Session, tenant, device_id, request.model_copy(update={'host_name': 'other'}))
    assert wrong_alias.value.status_code == 401
    assert not row.enrolled
    assert enroll_scoped(Session, tenant, device_id, request)
    assert row.enrolled and not row.leaser_selling_hold and row.sell_state == 'n/a'
    assert row.enroll_token_hash is None
    assert not enroll_scoped(Session, tenant, device_id, request)
    assert len(events) == 1
    assert events[0]['device_secret_hash'] == request.device_secret_sha256
    with pytest.raises(HTTPException) as changed_key:
        enroll_scoped(Session, tenant, device_id, request.model_copy(update={'device_secret_sha256': '0' * 64}))
    assert changed_key.value.status_code == 409


@pytest.mark.asyncio
async def test_shared_checkout_refuses_missing_capacity_and_stale_local_offer(monkeypatch):
    lease = SimpleNamespace(tenant_id=uuid4(), device_id=uuid4(), id=uuid4(), status=LeaseStatus.OFFERED)
    authority = SharedCapacity({(lease.tenant_id, lease.device_id)}, None)
    calls = []
    monkeypatch.setattr(authority, '_read', lambda statement, **_: calls.append(statement) or [(False,)])

    class Store:
        shared_capacity = authority
        current = lease

        @asynccontextmanager
        async def payment_callback_lock(self, *_):
            yield True

        def lease_by_id(self, *_):
            return self.current

    store = Store()
    with pytest.raises(HTTPException) as reservation:
        await reserve_for_intent(store, lease)
    assert reservation.value.status_code == 409
    with pytest.raises(HTTPException) as checkout:
        async with checkout_capacity(store, lease):
            pytest.fail('checkout proceeded without shared capacity')
    assert checkout.value.status_code == 409
    store.current = SimpleNamespace(device_id=lease.device_id, status=LeaseStatus.FAILED)
    with pytest.raises(HTTPException) as stale:
        async with checkout_capacity(store, lease):
            pytest.fail('checkout proceeded against a stale offer')
    assert stale.value.status_code == 409
    assert len(calls) == 2


def test_production_overlay_keeps_default_addresses_for_unconfigured_plane(monkeypatch):
    monkeypatch.delenv('HYPERMESH_WG_OVERLAY', raising=False)
    assert next_overlay_address(wg_overlay(), ['10.77.0.2/32']) == '10.77.0.3/32'
    monkeypatch.setenv('HYPERMESH_WG_OVERLAY', '10.78.0.0/24')
    assert next_overlay_address(wg_overlay(), ['10.77.0.2/32']) == '10.78.0.2/32'
    monkeypatch.setenv('HYPERMESH_WG_OVERLAY', '8.8.8.0/24')
    with pytest.raises(ValueError, match='private IPv4'):
        wg_overlay()


def test_shared_production_device_fails_closed_without_runtime_binding():
    lease = SimpleNamespace(tenant_id=uuid4(), device_id=uuid4())
    store = SimpleNamespace(shared_capacity=None, devices_for=lambda _: {
        lease.device_id: SimpleNamespace(serial='managed-fleet:shared:lab-one'),
    })
    with pytest.raises(HTTPException) as unavailable:
        authority_for(store, lease)
    assert unavailable.value.status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize('first', ['test', 'production'])
async def test_second_plane_is_refused_before_payment_when_either_plane_goes_first(monkeypatch, first):
    claimed = None
    payments = []

    def reserve(statement, **parameters):
        nonlocal claimed
        assert 'host_capacity.reserve' in statement
        if claimed is None:
            claimed = parameters['lease']
        return [(claimed == parameters['lease'],)]

    class Store:
        def __init__(self, label):
            self.label = label
            self.current = SimpleNamespace(
                tenant_id=uuid4(), device_id=uuid4(), id=uuid4(), status=LeaseStatus.OFFERED,
                self_use=False, accounting_backend=None, creation_intent={
                    'state': 'pending', 'amount_cents': 100, 'metadata': {},
                },
                created_at=datetime.now(UTC), refund_pending=None,
            )
            self.shared_capacity = SharedCapacity({(self.current.tenant_id, self.current.device_id)}, None)
            monkeypatch.setattr(self.shared_capacity, '_read', reserve)

        @asynccontextmanager
        async def payment_callback_lock(self, *_):
            yield True

        async def create_lease_payment(self, **parameters):
            payments.append(self.label)

    async def payment_lookup(*_):
        return None

    def commit(store, lease, *, updates, **_):
        assert store.current is lease
        assert updates['status'] is LeaseStatus.FAILED
        assert updates['creation_intent']['state'] == 'aborted'
        store.current = SimpleNamespace(**(vars(lease) | updates))
        return store.current

    monkeypatch.setattr(lease_reconciliation, 'refresh_lease', lambda store, *_: store.current)
    monkeypatch.setattr(lease_reconciliation, 'owner_payment', payment_lookup)
    monkeypatch.setattr(lease_reconciliation, 'commit_decision', commit)
    winner = Store(first)
    loser = Store('production' if first == 'test' else 'test')
    await lease_reconciliation.resume_intent(winner, winner.current, winner, None, authorization='fixture')
    with pytest.raises(HTTPException) as denied:
        await lease_reconciliation.resume_intent(loser, loser.current, loser, None, authorization='fixture')
    assert denied.value.status_code == 409
    assert payments == [first]
    assert loser.current.status is LeaseStatus.FAILED


def test_expired_shared_offer_keeps_a_terminal_owner_row_without_a_request_hash():
    from datetime import timedelta
    from unittest.mock import Mock

    from hypermesh_service.leases import _drop_expired_provisional_claims

    tenant, device_id, lease_id = uuid4(), uuid4(), uuid4()
    stale = SimpleNamespace(id=lease_id, device_id=device_id, created_at=datetime.now(UTC)-timedelta(minutes=10),
                            status=LeaseStatus.OFFERED, billing_record_id=None,
                            accounting_backend=None, offer_request_sha256=None)
    for covered in (False, True):
        rows = {lease_id: stale}
        release = Mock(return_value=True)
        store = SimpleNamespace(
            shared_capacity=SimpleNamespace(covers=lambda lease: covered),
            leases={tenant: rows}, leases_for=lambda tenant: rows,
            _persist=SimpleNamespace(release_provisional_claim=release),
        )
        _drop_expired_provisional_claims(store, tenant, device_id)
        release.assert_called_once_with(tenant, lease_id, stale.created_at, retain_receipt=covered)


def test_shared_release_accepts_failed_settlement_only_with_the_same_stop_and_revoke_proof():
    from sqlalchemy.dialects.postgresql import dialect

    from hypermesh_service.lease_transactions import closing_capacity_sql

    tenant, device = uuid4(), uuid4()
    ordinary = str(closing_capacity_sql(tenant, device).compile(dialect=dialect()))
    shared = str(closing_capacity_sql(tenant, device, include_failed=True).compile(dialect=dialect()))
    assert "failed_at IS NOT NULL" not in ordinary
    assert "failed_at IS NOT NULL" in shared and "ended_at IS NOT NULL" in shared
    assert "close_requested_at IS NOT NULL OR" in shared
    for required in ("revoked_ticket", "hypermesh_ticket", "hypermesh_tunnel", "hypermesh_job"):
        assert required in ordinary and required in shared


def test_shared_capacity_gets_fresh_managed_identity_token_for_each_connection(monkeypatch):
    from azure.core.exceptions import ClientAuthenticationError
    from azure import identity
    from hypermesh_service import shared_capacity

    client_id = str(uuid4())
    tenant, device = uuid4(), uuid4()
    monkeypatch.setenv('HYPERMESH_SHARED_CAPACITY_DEVICES',
                       json.dumps([{'tenant_id': str(tenant), 'device_id': str(device)}]))
    monkeypatch.setenv('HYPERMESH_SHARED_CAPACITY_DSN',
                       'postgresql+psycopg://host_capacity_test@capacity.example/host_capacity?sslmode=verify-full')
    monkeypatch.setenv('HYPERMESH_SHARED_CAPACITY_MANAGED_IDENTITY_CLIENT_ID', client_id)
    tokens = iter(['first', 'second'])
    listeners = {}

    class Credential:
        def __init__(self, *, client_id: str):
            assert client_id == expected_client

        def get_token(self, scope):
            assert scope == 'https://ossrdbms-aad.database.windows.net/.default'
            try:
                return SimpleNamespace(token=next(tokens))
            except StopIteration:
                raise ClientAuthenticationError('private authentication diagnostic') from None

    expected_client = client_id
    monkeypatch.setattr(identity, 'ManagedIdentityCredential', Credential)
    monkeypatch.setattr(shared_capacity, 'create_engine', lambda *args, **kwargs: object())
    monkeypatch.setattr(shared_capacity.event, 'listens_for',
                        lambda _, name: lambda handler: listeners.setdefault(name, handler))

    authority = SharedCapacity.from_environment()
    assert authority.devices == {(tenant, device)}
    connect = listeners['do_connect']
    for token in ('first', 'second'):
        params = {}
        connect(None, None, None, params)
        assert params == {'password': token}
    with pytest.raises(HTTPException) as error:
        connect(None, None, None, {})
    assert error.value.status_code == 503
    assert error.value.detail == 'Shared host capacity identity unavailable'

    monkeypatch.setenv('HYPERMESH_SHARED_CAPACITY_DSN',
                       'postgresql+psycopg://role:password@capacity.example/host_capacity?sslmode=verify-full')
    with pytest.raises(RuntimeError, match='Invalid shared host capacity authority configuration'):
        SharedCapacity.from_environment()


@pytest.mark.asyncio
async def test_login_scoped_capacity_refreshes_on_sweep(monkeypatch):
    from hypermesh_service import shared_capacity

    monkeypatch.setenv('HYPERMESH_SHARED_CAPACITY_SOURCE', 'database')
    monkeypatch.setenv('HYPERMESH_SHARED_CAPACITY_DSN',
                       'postgresql+psycopg://plane_capacity_test@capacity.example/host_capacity?sslmode=verify-full')
    monkeypatch.setenv('HYPERMESH_SHARED_CAPACITY_PASSWORD', 'fixture')
    urls = []
    monkeypatch.setattr(shared_capacity, 'create_engine', lambda url, **kwargs: urls.append(url))
    authority = SharedCapacity.from_environment()
    assert urls[0].password == 'fixture'
    assert not authority.participants_loaded
    tenant = uuid4()
    device = uuid4()
    store = SimpleNamespace(shared_capacity=authority, known_tenant_ids=lambda: [])
    results = iter([[(tenant, device)], [], [(tenant, uuid4())]])

    def read(statement):
        assert 'host_capacity.my_devices()' in statement
        return next(results)

    monkeypatch.setattr(authority, '_read', read)
    await lease_reconciliation.sweep_once(store, None, None)
    assert authority.devices == {(tenant, device)}
    await lease_reconciliation.sweep_once(store, None, None)
    assert not authority.devices
    await lease_reconciliation.sweep_once(store, None, None)
    assert len(authority.devices) == 1 and (tenant, device) not in authority.devices
    monkeypatch.setenv('HYPERMESH_SHARED_CAPACITY_DEVICES', '[]')
    with pytest.raises(RuntimeError, match='Invalid shared host capacity'):
        SharedCapacity.from_environment()


@pytest.mark.asyncio
async def test_unloaded_participants_preserve_delegated_lease_until_retry(monkeypatch):
    from hypermesh_service import startup_delegation

    lease = SimpleNamespace(tenant_id=uuid4(), device_id=uuid4(), id=uuid4(), status=LeaseStatus.STARTING)
    authority = SharedCapacity(None, None, database_source=True)
    store = SimpleNamespace(shared_capacity=authority, known_tenant_ids=lambda: [])
    visits = []

    def unavailable(statement):
        raise HTTPException(503, 'unavailable')

    async def reconcile(current):
        visits.append(current.shared_capacity.covers(lease))

    monkeypatch.setattr(startup_delegation, 'reconcile', reconcile)
    monkeypatch.setattr(authority, '_read', unavailable)
    assert not await lease_reconciliation.refresh_participants(store)
    await lease_reconciliation.sweep_once(store, None, None)
    assert visits == []
    with pytest.raises(HTTPException) as error:
        await startup_delegation.maintain(store, lease, None, None, datetime.now(UTC))
    assert error.value.status_code == 503
    assert lease.status == LeaseStatus.STARTING

    monkeypatch.setattr(authority, '_read', lambda statement: [(lease.tenant_id, lease.device_id)])
    await lease_reconciliation.sweep_once(store, None, None)
    monkeypatch.setattr(authority, '_read', unavailable)
    await lease_reconciliation.sweep_once(store, None, None)
    monkeypatch.setattr(authority, '_read', lambda statement: [])
    await lease_reconciliation.sweep_once(store, None, None)
    assert visits == [True, True, False]


@pytest.mark.parametrize('setting,value', [
    ('SOURCE', 'unknown-mode'), ('PASSWORD', ''), ('DSN', 'invalid-url'),
    ('DEVICES', 'unexpected-list'), ('MANAGED_IDENTITY_CLIENT_ID', 'unexpected-id'),
])
def test_capacity_configuration_names_setting_without_value(monkeypatch, setting, value):
    monkeypatch.setenv('HYPERMESH_SHARED_CAPACITY_SOURCE', 'database')
    monkeypatch.setenv('HYPERMESH_SHARED_CAPACITY_DSN',
                       'postgresql+psycopg://role@capacity.example/host_capacity?sslmode=verify-full')
    monkeypatch.setenv('HYPERMESH_SHARED_CAPACITY_' + setting, value)
    with pytest.raises(RuntimeError, match='HYPERMESH_SHARED_CAPACITY_' + setting) as error:
        SharedCapacity.from_environment()
    if value:
        assert value not in str(error.value)
