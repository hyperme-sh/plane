from datetime import UTC, datetime, timedelta
import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from hypermesh_service import startup_delegation as delegation, leases
from hypermesh_service.domain.models import LeaseStatus
from hypermesh_service.persist import dump_for_persist, _lease_from_row
from hypermesh_service.startup_lease import ISSUER, LEASE

NOW = datetime(2026, 12, 28, 1, 13, tzinfo=UTC)


@pytest.mark.parametrize("name", ["renter", "control"])
def test_bounded_grant_roundtrip_and_substitution(name):
    scope = delegation.SCOPES[name]
    row = delegation.contract(name, uuid4(), NOW)
    assert row.id != LEASE and row.billing_record_id is None and row.gross_cents == 0
    assert row.contract_until == NOW.replace(hour=2, minute=0)
    assert row.id == delegation.contract(name, uuid4(), NOW + timedelta(minutes=12)).id
    assert row.id != delegation.contract(name, row.device_id, row.contract_until).id
    assert delegation.beneficiary(_lease_from_row(dump_for_persist(row))) == scope
    for field in ("id", "tenant_id", "renter_organization_id", "renter_user_id",
                  "host_org_id", "device_id", "contract_id", "billing_record_id"):
        assert delegation.beneficiary(row.model_copy(update={field: uuid4()})) is None
    assert delegation.beneficiary(row.model_copy(update={"catalog_id": "other"})) is None


def test_test_only(monkeypatch):
    monkeypatch.setenv("PLANE_TEST_GATEWAY_DELEGATION", delegation.RULE)
    monkeypatch.setenv("PLANE_TEST_HOST_OWNER", delegation.HOST_SUBJECT)
    monkeypatch.setenv("KEYCLOAK_ISSUER", ISSUER)
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://plane_runtime@postgres:5432/plane")
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    assert delegation.enabled()
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "production")
    assert not delegation.enabled()


def test_reserve_before_start_and_stop_on_loss(monkeypatch):
    store = MagicMock()
    authority = store.shared_capacity
    authority.reserve = AsyncMock()
    authority.require_reservation = AsyncMock(side_effect=HTTPException(409))
    row = delegation.contract("control", uuid4(), NOW)
    monkeypatch.setattr(delegation, "still_eligible", lambda *args, **kwargs: True)
    start = AsyncMock()
    stop = AsyncMock()
    monkeypatch.setattr(leases, "_start_authorized_lease", start)
    monkeypatch.setattr(leases, "fail_lease", stop)
    authority.reserve.side_effect = HTTPException(409)
    with pytest.raises(HTTPException):
        asyncio.run(delegation.maintain(store, row, set(), {}, NOW))
    start.assert_not_awaited()
    authority.reserve.side_effect = None
    asyncio.run(delegation.maintain(store, row, set(), {}, NOW))
    start.assert_awaited_once_with(store, row, None)
    active = row.model_copy(update={"status": LeaseStatus.ACTIVE})
    asyncio.run(delegation.maintain(store, active, set(), {}, NOW))
    stop.assert_awaited_once_with(store, delegation.TENANT, row.id,
                                  reason="test_delegation_closed", stop_before_settlement=True)


def test_lost_binding_or_expiry_cannot_serve():
    row = delegation.contract("renter", uuid4(), NOW)
    assert not delegation.still_eligible(None, row, set(), {}, NOW)
    assert not delegation.still_eligible(None, row, set(delegation.SCOPES.values()), {}, row.contract_until)


def test_recipient_key_projection(monkeypatch):
    from types import SimpleNamespace
    from hypermesh_service import api_keys

    scope = delegation.SCOPES["renter"]
    def key(tenant=scope.tenant, org=scope.organization, kind="renter", fp="a"):
        return SimpleNamespace(tenant_id=tenant, organization_id=org, kind=kind, fingerprint=fp * 64)

    rows = [key(), key(tenant=uuid4(), fp="b"), key(org=uuid4(), fp="c"), key(kind="ir", fp="d")]
    monkeypatch.setattr(api_keys, "scoped_discovery", lambda *args: (set(), set(), rows))
    assert delegation.recipient_keys(None, None, scope) == ["a" * 64]


def test_idle_sweep_reads_persisted_leases_off_http_loop(monkeypatch):
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    monkeypatch.setenv("PLANE_TEST_MARKETPLACE_FIXTURE", "configured")
    monkeypatch.setattr(delegation, "datetime", MagicMock())
    delegation.datetime.now.return_value = NOW
    store = MagicMock()
    db = store._persist._session_factory.return_value.__enter__.return_value
    loop_thread = threading.get_ident()

    def idle(query):
        assert threading.get_ident() != loop_thread
        params = query.compile().params.values()
        assert delegation.TENANT in params and delegation.RULE in params
        assert list(delegation.LIVE) in params
        return False

    db.scalar.side_effect = idle
    asyncio.run(delegation.reconcile(store))
    db.scalar.assert_called_once()
    store.reload_host_eligibility.assert_not_called()
    store.release_tenant_job_lock.assert_called_once_with(delegation.TENANT, delegation.RULE)

    db.scalar.side_effect = RuntimeError("database unavailable")
    with pytest.raises(RuntimeError, match="database unavailable"):
        asyncio.run(delegation.reconcile(store))
    assert store.release_tenant_job_lock.call_count == 2


@pytest.mark.parametrize("hour,minute,expected", [(5, 7, 0), (5, 27, 0), (6, 0, 1), (6, 11, 1), (7, 7, 0)])
def test_paid_checkout_turn(monkeypatch, hour, minute, expected):
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    monkeypatch.setenv("PLANE_TEST_MARKETPLACE_FIXTURE", "configured")
    monkeypatch.setattr(delegation, "datetime", MagicMock())
    delegation.datetime.now.return_value = NOW.replace(hour=hour, minute=minute)
    monkeypatch.setattr(delegation, "enabled", lambda: True)
    monkeypatch.setattr(delegation, "recipients", lambda _: set(delegation.SCOPES.values()))
    monkeypatch.setattr(delegation, "certified_catalog_ids_by_device", lambda *_: {})
    placement = MagicMock(return_value=[])
    monkeypatch.setattr(delegation, "list_renter_host_devices", placement)
    monkeypatch.setattr(delegation, "delegated_candidates", lambda *_: ())
    maintain = AsyncMock()
    monkeypatch.setattr(delegation, "maintain", maintain)
    store = MagicMock()
    db = store._persist._session_factory.return_value.__enter__.return_value
    db.scalar.return_value = True
    row = delegation.contract("control", uuid4(), NOW)
    store.leases_for.return_value = {row.id: row}
    asyncio.run(delegation.reconcile(store))
    maintain.assert_awaited_once()
    assert placement.call_count == expected


@pytest.mark.parametrize("blocked", ["none", "paid", "offer", "outside", "busy", "expiry", "unbound"])
def test_on_demand_queues_only_fixed_idle_grants(monkeypatch, blocked):
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    monkeypatch.setenv("PLANE_TEST_MARKETPLACE_FIXTURE", "configured")
    monkeypatch.setattr(delegation, "datetime", MagicMock())
    delegation.datetime.now.return_value = NOW.replace(minute=50 if blocked == "expiry" else 13)
    monkeypatch.setattr(delegation, "enabled", lambda: blocked != "unbound")
    monkeypatch.setattr(delegation, "recipients", lambda _: set(delegation.SCOPES.values()))
    monkeypatch.setattr(delegation, "certified_catalog_ids_by_device", lambda *_: {})
    monkeypatch.setattr(delegation, "list_renter_host_devices", lambda *_: [])
    devices = {scope: uuid4() for scope in delegation.SCOPES.values()}
    monkeypatch.setattr(delegation, "delegated_candidates", lambda _, scope, *args: [devices[scope]])
    maintain = AsyncMock()
    monkeypatch.setattr(delegation, "maintain", maintain)
    store = MagicMock()
    store.try_tenant_job_lock.return_value = blocked != "busy"
    store.shared_capacity.covers.return_value = blocked != "outside"
    leases = {}
    store.leases_for.return_value = leases

    def locked_insert(row):
        if blocked in {"paid", "offer"}:
            return False
        leases[row.id] = row
        return True

    store.add_lease_unless_lab_reserved.side_effect = locked_insert
    if blocked in {"expiry", "unbound"}:
        with pytest.raises(RuntimeError):
            asyncio.run(delegation.reconcile(store, on_demand=True))
        store.release_tenant_job_lock.assert_called_once()
    else:
        for _ in range(2):
            asyncio.run(delegation.reconcile(store, on_demand=True))
    assert len(leases) == (2 if blocked == "none" else 0)
    for row in leases.values():
        assert devices[delegation.beneficiary(row)] == row.device_id
        assert row.contract_until == NOW.replace(hour=2, minute=0)
    maintain.assert_not_awaited()


@pytest.mark.parametrize("case,expected", [
    ("local", 202), ("remote", 404), ("forwarded", 404), ("production", 404),
    ("busy", 409), ("missing", 503), ("denied", 401),
])
def test_qualification_requires_local_test_owner(monkeypatch, case, expected):
    from hypermesh_service import capacity_readiness, internal_auth, lease_reconciliation

    request = MagicMock()
    request.client.host = "192.0.2.1" if case == "remote" else "127.0.0.1"
    request.headers = {"host": "127.0.0.1:8000"}
    if case == "forwarded":
        request.headers["forwarded"] = "external"
    auth = MagicMock(side_effect=HTTPException(401) if case == "denied" else None)
    monkeypatch.setattr(internal_auth, "require_internal_settle", auth)
    monkeypatch.setattr(delegation, "enabled", lambda: case != "production")
    sweep = AsyncMock(return_value=case != "busy")
    monkeypatch.setattr(delegation, "reconcile", sweep)
    monkeypatch.setattr(lease_reconciliation, "refresh_participants", AsyncMock(return_value=case != "missing"))
    try:
        response = asyncio.run(capacity_readiness.qualify_gateway(request))
    except HTTPException as exc:
        assert case == "denied" and exc.status_code == expected
    else:
        assert response.status_code == expected
    if case in {"local", "busy"}:
        auth.assert_called_once_with(request)
        sweep.assert_awaited_once_with(request.app.state.hm_store, on_demand=True)
    else:
        sweep.assert_not_awaited()


@pytest.mark.parametrize("responses,expected", [
    ([202], 0), ([409, 202], 0), ([503, 409, 202], 0),
    ([409] * 3, 26), ([503] * 3, 27), ([401], 23), ([403], 23),
    ([404], 24), ([500], 25), ([TimeoutError()], 21), ([OSError()], 22),
])
def test_sweep_retries_only_explicit_transient_responses(monkeypatch, responses, expected):
    from hypermesh_service import startup_qualification as client

    call = MagicMock(side_effect=responses)
    sleep = MagicMock()
    monkeypatch.setattr(client, "request", call)
    monkeypatch.setattr(client, "utc_now", lambda: NOW)
    monkeypatch.setattr(client, "time", MagicMock(sleep=sleep, monotonic=lambda: 0))
    assert client.sweep() == expected
    assert call.call_count == len(responses)
    assert [c.args[0] for c in sleep.call_args_list] == [1, 3][:len(responses) - 1]


@pytest.mark.parametrize("next_time,elapsed,expected", [
    (NOW.replace(minute=50), 1, 20), (NOW + timedelta(hours=1), 1, 20), (NOW, 40, 21),
])
def test_sweep_cannot_retry_outside_budget(monkeypatch, next_time, elapsed, expected):
    from hypermesh_service import startup_qualification as client

    call = MagicMock(return_value=409)
    monkeypatch.setattr(client, "request", call)
    monkeypatch.setattr(client, "utc_now", MagicMock(side_effect=[NOW, NOW, next_time]))
    monkeypatch.setattr(client, "time", MagicMock(monotonic=MagicMock(side_effect=[0, 0, elapsed])))
    assert client.sweep() == expected
    call.assert_called_once_with(40)
