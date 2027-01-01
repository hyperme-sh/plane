from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID, FYBER_HOST_ORG_ID
"""Fleet health: heartbeat snapshot, staleness gates, alerts, and ops authz."""


import logging
from payment_owner_fixture import settled_payment
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException

from api.infrastructure.security.api_key_exchange_jwt import mint_api_key_session_jwt
from api.infrastructure.security.tenant_session_jwt import mint_tenant_session_jwt
from controlplane_events.payloads.payment_events import PaymentSucceededPayload
from hypermesh_service.domain.models import (
    AgentHealth,
    FleetAlertKind,
    FleetAlertState,
    Lease,
    LeaseKind,
    LeaseStatus,
    LoadedInstanceState,
    PathBState,
    PlaneRole,
    SellState,
    TicketPurpose,
    Tunnel,
    TunnelStatus,
)
from hypermesh_service.fleet_health import (
    DEFAULT_HANDSHAKE_STALE_S,
    DEFAULT_HEARTBEAT_STALE_S,
    DEFAULT_SYNC_FAIL_S,
    LEASE_START_STALE,
    device_is_heartbeat_stale,
    evaluate_fleet_alerts,
    heartbeat_is_stale,
    record_device_health,
)
from hypermesh_service.leases import (
    P2_NOTHING_CERTIFIED,
    _enqueue_lease_start,
    apply_payment_succeeded,
    list_renter_host_devices,
    pick_device,
)
from hypermesh_service.domain.models import LeaseCreate
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.store import HypermeshStore, new_seeded_store
from conftest import agent_headers, internal_settle_headers, tenant_session_headers
from conftest import as_operator


def _now() -> datetime:
    return datetime.now(UTC)


def _arm(store, *, age_s: int | None, host_org_id: uuid.UUID | None = None):
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    heartbeat = None if age_s is None else _now() - timedelta(seconds=age_s)
    updated = device.model_copy(
        update={
            "sell_state": SellState.SELLING,
            "enrolled": True,
            "path_b_state": PathBState.GREEN,
            "loaded_instance_state": LoadedInstanceState.GREEN,
            "loaded_catalog_id": CATALOG_LLAMA_8B,
            "last_heartbeat_at": heartbeat,
            "role": PlaneRole.HOST,
            "host_org_id": host_org_id or device.host_org_id,
        }
    )
    store.devices_for(MARKETPLACE_TENANT_ID)[updated.id] = updated
    return updated


def _lease(device, *, status: LeaseStatus) -> Lease:
    return Lease(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        kind=LeaseKind.P2_LOADED_MODEL,
        status=status,
        renter_user_id=uuid.uuid4(),
        class_id=device.class_id,
        catalog_id=CATALOG_LLAMA_8B,
        device_id=device.id,
        host_org_id=device.host_org_id,
        reserved_hours=1,
        billing_record_id=uuid.uuid4(),
        created_at=_now(),
        activated_at=_now() if status is LeaseStatus.ACTIVE else None,
    )


def _save_lease(store, lease: Lease) -> Lease:
    store.leases_for(lease.tenant_id)[lease.id] = lease
    return lease


def _open(store, device_id: uuid.UUID, kind: FleetAlertKind):
    return [
        row
        for row in store.fleet_alerts_for(MARKETPLACE_TENANT_ID).values()
        if row.device_id == device_id
        and row.kind is kind
        and row.state is FleetAlertState.OPEN
    ]


def _headers(
    *,
    roles: list[str],
    permissions: list[str] | None = None,
    host_org_id: uuid.UUID | None = None,
    sub: str = "22222222-2222-2222-2222-222222222222",
) -> dict[str, str]:
    claims: dict[str, object] = {
        "sub": sub,
        "email": "user@example.com",
        "realm_access": {"roles": roles},
        "groups": roles,
        "scope": "openid",
    }
    if permissions:
        claims["permissions"] = permissions
    if host_org_id is not None:
        claims["host_org_id"] = str(host_org_id)
    token = mint_tenant_session_jwt(
        claims=claims,
        tenant_id=MARKETPLACE_TENANT_ID,
        extra_roles=roles,
        extra_permissions=permissions,
    )
    return {
        "X-Tenant-ID": str(MARKETPLACE_TENANT_ID),
        "Authorization": f"Bearer {token}",
    }


def _health(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "tunnel_state": "allocated",
        "last_sync_at": "2026-09-25T12:00:00Z",
        "last_sync_error_class": None,
        "last_sync_http_status": None,
        "handshake_age_s": 12,
        "wg_pid": 4242,
        "wg_port": 51820,
        "lease_container_count": 1,
        "build_commit": "ab" * 20,
    }
    body.update(overrides)
    return {key: value for key, value in body.items() if value is not None or key in overrides}


async def _enroll(http_client, tenant_headers, *, serial: str, host_org_id: uuid.UUID) -> tuple[str, str]:
    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=as_operator(tenant_headers),
        json={
            "class_id": "nx-volume",
            "host_org_id": str(host_org_id),
            "serial": serial,
            "path_a": {
                "sku": "Super J4012",
                "vendor": "Seeed",
                "module": "Orin NX 16GB",
                "intake_result": "accepted",
                "identity": serial,
            },
        },
    )
    assert created.status_code == 201, created.text
    device_id = created.json()["id"]
    enrolled = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={"enroll_token": created.json()["issued_enroll_token"]},
    )
    assert enrolled.status_code == 200, enrolled.text
    return device_id, enrolled.json()["device_secret"]


def test_heartbeat_staleness_is_strictly_older_than_the_window() -> None:
    now = datetime(2026, 9, 25, tzinfo=UTC)
    window = DEFAULT_HEARTBEAT_STALE_S
    assert heartbeat_is_stale(now - timedelta(seconds=window), window, now) is False
    assert heartbeat_is_stale(now - timedelta(seconds=window + 1), window, now) is True
    assert heartbeat_is_stale(None, window, now) is False


def test_thresholds_come_from_the_database_row_not_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("HEARTBEAT_STALE_S", "1")
    monkeypatch.setenv("HANDSHAKE_STALE_S", "1")
    monkeypatch.setenv("SYNC_FAIL_S", "1")
    monkeypatch.setenv("EXPECTED_BUILD_COMMIT", "abc")
    store = new_seeded_store()
    config = store.fleet_health_config_for(MARKETPLACE_TENANT_ID)[MARKETPLACE_TENANT_ID]
    assert config.heartbeat_stale_s == DEFAULT_HEARTBEAT_STALE_S == 180
    assert config.handshake_stale_s == DEFAULT_HANDSHAKE_STALE_S == 300
    assert config.sync_fail_s == DEFAULT_SYNC_FAIL_S == 300
    assert config.expected_build_commit is None


def test_staleness_both_sides_of_the_window_gate_offers_only() -> None:
    store = new_seeded_store()
    fresh = _arm(store, age_s=30)
    assert device_is_heartbeat_stale(store, fresh) is False
    assert any(row.id == fresh.id for row in list_renter_host_devices(store, MARKETPLACE_TENANT_ID))
    body = LeaseCreate(request_id=uuid.uuid4(),
        kind=LeaseKind.P2_LOADED_MODEL,
        catalog_id=CATALOG_LLAMA_8B,
        device_id=fresh.id,
        renter_user_id=uuid.uuid4(),
        purpose=TicketPurpose.RENTER,
    )
    assert pick_device(store, MARKETPLACE_TENANT_ID, body).id == fresh.id

    stale = _arm(store, age_s=600)
    assert device_is_heartbeat_stale(store, stale) is True
    assert all(row.id != stale.id for row in list_renter_host_devices(store, MARKETPLACE_TENANT_ID))
    with pytest.raises(HTTPException) as exc:
        pick_device(store, MARKETPLACE_TENANT_ID, body)
    assert exc.value.status_code == 409
    assert exc.value.detail == P2_NOTHING_CERTIFIED

    missing = _arm(store, age_s=None)
    assert device_is_heartbeat_stale(store, missing) is False
    assert any(row.id == missing.id for row in list_renter_host_devices(store, MARKETPLACE_TENANT_ID))


async def test_stale_payment_does_not_start_or_refund() -> None:
    store = new_seeded_store()
    device = _arm(store, age_s=600)
    offered = _save_lease(store, _lease(device, status=LeaseStatus.OFFERED))
    result = await apply_payment_succeeded(
        store,
        PaymentSucceededPayload(
            tenant_id=MARKETPLACE_TENANT_ID,
            billing_record_id=offered.billing_record_id,
            amount_cents=1800,
        ),
    payment=settled_payment(offered),)
    assert result.status is LeaseStatus.PAID
    assert result.ended_at is None
    assert not any(
        job.lease_id == offered.id
        for job in store.jobs_for(MARKETPLACE_TENANT_ID).values()
    )


async def test_stale_never_touches_an_active_lease() -> None:
    store = new_seeded_store()
    device = _arm(store, age_s=1000)
    active = _save_lease(store, _lease(device, status=LeaseStatus.ACTIVE))
    jobs_before = {job.id for job in store.jobs_for(MARKETPLACE_TENANT_ID).values()}
    evaluate_fleet_alerts(store)
    kept = store.leases_for(MARKETPLACE_TENANT_ID)[active.id]
    assert kept.status is LeaseStatus.ACTIVE
    assert kept.ended_at is None
    assert {job.id for job in store.jobs_for(MARKETPLACE_TENANT_ID).values()} == jobs_before
    replay = await apply_payment_succeeded(
        store,
        PaymentSucceededPayload(
            tenant_id=MARKETPLACE_TENANT_ID,
            billing_record_id=active.billing_record_id,
            amount_cents=1800,
        ),
    payment=settled_payment(active),)
    assert replay.status is LeaseStatus.ACTIVE
    assert replay.ended_at is None
    with pytest.raises(HTTPException) as exc:
        _enqueue_lease_start(store, replay)
    assert exc.value.status_code == 409
    assert exc.value.detail == LEASE_START_STALE
    assert store.leases_for(MARKETPLACE_TENANT_ID)[active.id].status is LeaseStatus.ACTIVE
    assert not any(
        job.kind.value == "lease_stop"
        for job in store.jobs_for(MARKETPLACE_TENANT_ID).values()
    )


def test_fresh_heartbeat_can_enqueue_a_new_lease_start() -> None:
    store = new_seeded_store()
    device = _arm(store, age_s=30)
    paid = _save_lease(store, _lease(device, status=LeaseStatus.PAID))
    job = _enqueue_lease_start(store, paid)
    assert job.kind.value == "lease_start"
    assert store.leases_for(MARKETPLACE_TENANT_ID)[paid.id].status is LeaseStatus.PAID


def test_heartbeat_stale_alert_opens_once_without_a_health_row(caplog) -> None:
    store = new_seeded_store()
    device = _arm(store, age_s=1000)
    assert store.device_health_for(MARKETPLACE_TENANT_ID).get(device.id) is None
    with caplog.at_level(logging.INFO, logger="hypermesh_service.fleet_health"):
        evaluate_fleet_alerts(store)
        evaluate_fleet_alerts(store)
    opened = _open(store, device.id, FleetAlertKind.HEARTBEAT_STALE)
    assert len(opened) == 1
    assert caplog.text.count("fleet alert open") == 1
    assert "fleet alert resolved" not in caplog.text
    assert _open(store, device.id, FleetAlertKind.HANDSHAKE_STALE) == []
    assert _open(store, device.id, FleetAlertKind.TUNNEL_SYNC_FAILING) == []
    assert _open(store, device.id, FleetAlertKind.BUILD_DRIFT) == []
    _arm(store, age_s=10)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="hypermesh_service.fleet_health"):
        evaluate_fleet_alerts(store)
        evaluate_fleet_alerts(store)
    assert _open(store, device.id, FleetAlertKind.HEARTBEAT_STALE) == []
    resolved = [
        row
        for row in store.fleet_alerts_for(MARKETPLACE_TENANT_ID).values()
        if row.device_id == device.id and row.kind is FleetAlertKind.HEARTBEAT_STALE
    ]
    assert len(resolved) == 1
    assert resolved[0].state is FleetAlertState.RESOLVED
    assert resolved[0].resolved_at is not None
    assert caplog.text.count("fleet alert resolved") == 1
    assert "fleet alert open" not in caplog.text


def test_handshake_stale_opens_once_and_resolves(caplog) -> None:
    store = new_seeded_store()
    device = _arm(store, age_s=10)
    now = _now()
    tunnel = Tunnel(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        lease_id=uuid.uuid4(),
        device_id=device.id,
        status=TunnelStatus.ALLOCATED,
        endpoint="203.0.113.10:51820",
        server_public_key="server-pub",
        allowed_ips="10.8.0.2/32",
        client_address="10.8.0.2",
        created_at=now,
    )
    store.tunnels_for(MARKETPLACE_TENANT_ID)[tunnel.id] = tunnel
    record_device_health(
        store,
        device,
        AgentHealth(handshake_age_s=DEFAULT_HANDSHAKE_STALE_S + 1, tunnel_state="allocated"),
        now,
    )
    with caplog.at_level(logging.INFO, logger="hypermesh_service.fleet_health"):
        evaluate_fleet_alerts(store, now=now)
        evaluate_fleet_alerts(store, now=now)
    assert len(_open(store, device.id, FleetAlertKind.HANDSHAKE_STALE)) == 1
    assert caplog.text.count("fleet alert open") == 1
    record_device_health(
        store,
        device,
        AgentHealth(handshake_age_s=1, tunnel_state="allocated"),
        now,
    )
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="hypermesh_service.fleet_health"):
        evaluate_fleet_alerts(store, now=now)
    assert _open(store, device.id, FleetAlertKind.HANDSHAKE_STALE) == []
    assert caplog.text.count("fleet alert resolved") == 1


def test_tunnel_sync_failing_opens_once_and_resolves(caplog) -> None:
    store = new_seeded_store()
    device = _arm(store, age_s=10)
    now = _now()
    record_device_health(
        store,
        device,
        AgentHealth(last_sync_error_class="TimeoutError", tunnel_state="allocated"),
        now,
    )
    evaluate_fleet_alerts(store, now=now)
    assert _open(store, device.id, FleetAlertKind.TUNNEL_SYNC_FAILING) == []
    current = store.device_health_for(MARKETPLACE_TENANT_ID)[device.id]
    aged = current.model_copy(
        update={"sync_error_since": now - timedelta(seconds=DEFAULT_SYNC_FAIL_S + 1)}
    )
    store.device_health_for(MARKETPLACE_TENANT_ID)[device.id] = aged
    with caplog.at_level(logging.INFO, logger="hypermesh_service.fleet_health"):
        evaluate_fleet_alerts(store, now=now)
        evaluate_fleet_alerts(store, now=now)
    assert len(_open(store, device.id, FleetAlertKind.TUNNEL_SYNC_FAILING)) == 1
    assert caplog.text.count("fleet alert open") == 1
    record_device_health(store, device, AgentHealth(tunnel_state="allocated"), now)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="hypermesh_service.fleet_health"):
        evaluate_fleet_alerts(store, now=now)
    assert _open(store, device.id, FleetAlertKind.TUNNEL_SYNC_FAILING) == []
    assert caplog.text.count("fleet alert resolved") == 1


def test_build_drift_silent_when_expected_unset_then_opens_and_resolves(caplog) -> None:
    store = new_seeded_store()
    device = _arm(store, age_s=10)
    now = _now()
    reported = "ab" * 20
    record_device_health(store, device, AgentHealth(build_commit=reported), now)
    evaluate_fleet_alerts(store, now=now)
    assert _open(store, device.id, FleetAlertKind.BUILD_DRIFT) == []
    from hypermesh_service.fleet_health import set_expected_build_commit

    set_expected_build_commit(store, MARKETPLACE_TENANT_ID, "cd" * 20)
    with caplog.at_level(logging.INFO, logger="hypermesh_service.fleet_health"):
        evaluate_fleet_alerts(store, now=now)
        evaluate_fleet_alerts(store, now=now)
    assert len(_open(store, device.id, FleetAlertKind.BUILD_DRIFT)) == 1
    assert caplog.text.count("fleet alert open") == 1
    set_expected_build_commit(store, MARKETPLACE_TENANT_ID, reported.upper())
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="hypermesh_service.fleet_health"):
        evaluate_fleet_alerts(store, now=now)
    assert _open(store, device.id, FleetAlertKind.BUILD_DRIFT) == []
    assert caplog.text.count("fleet alert resolved") == 1


def test_health_round_trip_survives_a_new_store() -> None:
    session = MemoryPersistSession()
    store = new_seeded_store(session)
    device = _arm(store, age_s=5)
    now = _now()
    record_device_health(
        store,
        device,
        AgentHealth(
            tunnel_state="up",
            handshake_age_s=4,
            wg_port=51820,
            build_commit="aa",
        ),
        now,
    )
    second = HypermeshStore(session)
    row = second.device_health_for(MARKETPLACE_TENANT_ID)[device.id]
    assert row.tunnel_state == "up"
    assert row.handshake_age_s == 4
    assert row.wg_port == 51820
    assert row.build_commit == "aa"
    assert row.received_at is not None


@pytest.mark.asyncio
async def test_heartbeat_stores_health_and_ignores_a_later_heartbeat_without_it(
    http_client, app, tenant_headers, monkeypatch
) -> None:
    from hypermesh_service.interfaces.api import routes
    from hypermesh_service.store import HypermeshStore

    observed = []

    async def observe_before_notification_returns(url, tenant, identifier):
        reader = HypermeshStore(app.state.hm_store._persist)
        device = reader.devices_with_current_health(tenant)[identifier]
        health = reader.device_health_for(tenant).get(identifier)
        observed.append((device.last_heartbeat_at, health.received_at if health else None))

    monkeypatch.setattr(routes, "notify_device_heartbeat", observe_before_notification_returns)
    monkeypatch.setattr(app.state, "heartbeat_notify_url", "https://notify.invalid", raising=False)
    device_id, secret = await _enroll(
        http_client,
        tenant_headers,
        serial="FLEET-HEALTH-1",
        host_org_id=FYBER_HOST_ORG_ID,
    )
    headers = agent_headers(tenant_headers, secret)
    accepted = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=headers,
        json={
            "device_id": device_id,
            "health": _health(extra_field="not-a-secret"),
        },
    )
    assert accepted.status_code == 200, accepted.text
    store = app.state.hm_store
    row = store.device_health_for(MARKETPLACE_TENANT_ID)[uuid.UUID(device_id)]
    assert row.tunnel_state == "allocated"
    assert row.wg_port == 51820
    assert row.lease_container_count == 1
    assert row.build_commit == "ab" * 20
    assert not hasattr(row, "extra_field")
    received = row.received_at
    assert observed == [(received, received)]
    bare = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=headers,
        json={"device_id": device_id},
    )
    assert bare.status_code == 200, bare.text
    again = store.device_health_for(MARKETPLACE_TENANT_ID)[uuid.UUID(device_id)]
    assert again.received_at == received
    assert again.build_commit == row.build_commit
    portal = await http_client.get(
        "/api/v1/hypermesh/devices?view=portal",
        headers=tenant_headers,
    )
    assert portal.status_code == 200, portal.text
    viewed = next(item for item in portal.json() if item["id"] == device_id)
    assert viewed["stale"] is False
    assert viewed["health_received_at"] is not None


@pytest.mark.asyncio
async def test_mismatched_device_cannot_write_health(http_client, app, tenant_headers) -> None:
    first_id, first_secret = await _enroll(
        http_client,
        tenant_headers,
        serial="FLEET-HEALTH-A",
        host_org_id=FYBER_HOST_ORG_ID,
    )
    second_id, _second_secret = await _enroll(
        http_client,
        tenant_headers,
        serial="FLEET-HEALTH-B",
        host_org_id=uuid.uuid4(),
    )
    refused = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=agent_headers(tenant_headers, first_secret),
        json={"device_id": second_id, "health": _health()},
    )
    assert refused.status_code == 403, refused.text
    store = app.state.hm_store
    assert store.device_health_for(MARKETPLACE_TENANT_ID).get(uuid.UUID(first_id)) is None
    assert store.device_health_for(MARKETPLACE_TENANT_ID).get(uuid.UUID(second_id)) is None


@pytest.mark.asyncio
async def test_bad_health_is_rejected(http_client, tenant_headers) -> None:
    device_id, secret = await _enroll(
        http_client,
        tenant_headers,
        serial="FLEET-HEALTH-BAD",
        host_org_id=FYBER_HOST_ORG_ID,
    )
    refused = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=agent_headers(tenant_headers, secret),
        json={
            "device_id": device_id,
            "health": {"wg_port": 0, "build_commit": "not-hex"},
        },
    )
    assert refused.status_code == 422, refused.text


@pytest.mark.asyncio
async def test_portal_host_view_marks_a_stale_heartbeat(http_client, app, tenant_headers) -> None:
    device_id, secret = await _enroll(
        http_client,
        tenant_headers,
        serial="FLEET-HEALTH-STALE",
        host_org_id=FYBER_HOST_ORG_ID,
    )
    beat = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=agent_headers(tenant_headers, secret),
        json={"device_id": device_id},
    )
    assert beat.status_code == 200, beat.text
    store = app.state.hm_store
    device = store.devices_for(MARKETPLACE_TENANT_ID)[uuid.UUID(device_id)]
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device.model_copy(
        update={"last_heartbeat_at": _now() - timedelta(seconds=1000)}
    )
    portal = await http_client.get(
        "/api/v1/hypermesh/devices?view=portal",
        headers=tenant_headers,
    )
    viewed = next(item for item in portal.json() if item["id"] == device_id)
    assert viewed["stale"] is True
    assert viewed["health_received_at"] is None


@pytest.mark.asyncio
async def test_ops_authz_admin_host_and_renter(http_client, app, tenant_headers) -> None:
    org_a = uuid.uuid4()
    org_b = uuid.uuid4()
    device_a, secret_a = await _enroll(
        http_client, tenant_headers, serial="FLEET-ORG-A", host_org_id=org_a
    )
    device_b, secret_b = await _enroll(
        http_client, tenant_headers, serial="FLEET-ORG-B", host_org_id=org_b
    )
    for device_id, secret in ((device_a, secret_a), (device_b, secret_b)):
        beat = await http_client.post(
            "/api/v1/hypermesh/agent/heartbeat",
            headers=agent_headers(tenant_headers, secret),
            json={"device_id": device_id, "health": _health()},
        )
        assert beat.status_code == 200, beat.text
    store = app.state.hm_store
    for device_id in (device_a, device_b):
        device = store.devices_for(MARKETPLACE_TENANT_ID)[uuid.UUID(device_id)]
        store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device.model_copy(
            update={"last_heartbeat_at": _now() - timedelta(seconds=1000)}
        )
    evaluate_fleet_alerts(store)

    admin = await http_client.get(
        "/api/v1/hypermesh/ops/fleet-health",
        headers=_headers(roles=["admin"], permissions=["operator:console"]),
    )
    assert admin.status_code == 200, admin.text
    admin_ids = {row["device_id"] for row in admin.json()["devices"]}
    assert device_a in admin_ids
    assert device_b in admin_ids
    admin_alert_devices = {row["device_id"] for row in admin.json()["alerts"]}
    assert device_a in admin_alert_devices
    assert device_b in admin_alert_devices

    host = await http_client.get(
        "/api/v1/hypermesh/ops/fleet-health",
        headers=_headers(roles=["host"], host_org_id=org_a),
    )
    assert host.status_code == 200, host.text
    assert {row["device_id"] for row in host.json()["devices"]} == {device_a}
    assert {row["device_id"] for row in host.json()["alerts"]} == {device_a}

    unbound = await http_client.get(
        "/api/v1/hypermesh/ops/fleet-health",
        headers=_headers(roles=["host"]),
    )
    assert unbound.status_code == 200, unbound.text
    assert unbound.json()["devices"] == []
    assert unbound.json()["alerts"] == []

    renter = await http_client.get(
        "/api/v1/hypermesh/ops/fleet-health",
        headers=tenant_session_headers(MARKETPLACE_TENANT_ID),
    )
    assert renter.status_code == 403, renter.text

    org_admin = await http_client.get(
        "/api/v1/hypermesh/ops/fleet-health",
        headers=_headers(roles=["admin"]),
    )
    assert org_admin.status_code == 403, org_admin.text

    service = mint_api_key_session_jwt(
        key_record_id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        scopes=[],
        purpose="service",
    )
    fleet = await http_client.get(
        "/api/v1/hypermesh/ops/fleet-health",
        headers={
            "X-Tenant-ID": str(MARKETPLACE_TENANT_ID),
            "Authorization": f"Bearer {service}",
        },
    )
    assert fleet.status_code == 200, fleet.text
    assert device_b in {row["device_id"] for row in fleet.json()["devices"]}


@pytest.mark.asyncio
async def test_deploy_path_sets_expected_commit_and_users_cannot(
    http_client, tenant_headers
) -> None:
    refused = await http_client.post(
        "/api/v1/hypermesh/internal/fleet-health/expected-build",
        headers=tenant_headers,
        json={"expected_build_commit": "ab"},
    )
    assert refused.status_code == 401, refused.text
    saved = await http_client.post(
        "/api/v1/hypermesh/internal/fleet-health/expected-build",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={"expected_build_commit": "ABCD"},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["expected_build_commit"] == "abcd"
    cleared = await http_client.post(
        "/api/v1/hypermesh/internal/fleet-health/expected-build",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={"expected_build_commit": ""},
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["expected_build_commit"] is None


def test_tunnel_recovery_does_not_change_hardware_shape_or_certification():
    from hypermesh_service.certification_shape import CertificationShape
    from hypermesh_service.fleet_health import attach_host_health

    store = new_seeded_store()
    now = _now()
    hardware = {"cpu": "arm64", "gpus": ["Jetson"], "memory_bytes": 16 << 30}
    shape = CertificationShape.model_validate(hardware)
    device = _arm(store, age_s=0).model_copy(update={
        "hardware_shape_signature": shape.signature,
        "observed_environment_hash": "sha256:" + "c" * 64,
        "certified_environment_hash": "sha256:" + "c" * 64,
        "last_path_b_at": now,
    })
    tunnel = Tunnel(
        id=uuid.uuid4(), tenant_id=device.tenant_id, lease_id=uuid.uuid4(),
        device_id=device.id, status=TunnelStatus.ALLOCATED, endpoint="203.0.113.10:51820",
        server_public_key="server-pub", peer_public_key="host-pub", allowed_ips="10.8.0.2/32",
        client_address="10.8.0.2", created_at=now, ack_applied=True,
    )
    conditions = ((150, "http_5xx", "sync_failed"), (9400, None, "ready"), (400, None, "ready"))
    for actual_mbps, sync_error, readiness in conditions:
        health = AgentHealth.model_validate({
            "tunnel_state": "allocated", "handshake_age_s": 12,
            "last_sync_error_class": sync_error,
            "link_speed_mbps": 10_000, "measured_throughput_mbps": actual_mbps,
        })
        record_device_health(store, device, health, now)
        status = attach_host_health(store, device, device.to_host_status(tunnel, store=store), now=now)
        assert status.tunnel_readiness == readiness
        assert status.certification_fresh is True
        assert device.hardware_shape_signature == CertificationShape.model_validate(hardware).signature
    record_device_health(store, device, AgentHealth(
        tunnel_state="allocated", handshake_age_s=DEFAULT_HANDSHAKE_STALE_S - 10,
    ), now)
    later = now + timedelta(seconds=30)
    status = attach_host_health(store, device, device.to_host_status(tunnel, store=store), now=later)
    assert status.stale is False
    assert status.tunnel_readiness == "handshake_stale"
    assert status.certification_fresh is True


def test_host_status_build_matches_only_the_current_heartbeat():
    from hypermesh_service.fleet_health import attach_host_health

    store = new_seeded_store()
    device = _arm(store, age_s=0)
    heartbeat = device.last_heartbeat_at
    build = {"channel": "test", "version": "0.0.247", "commit": "a" * 40, "number": 247}
    health = AgentHealth(**{f"build_{key}": value for key, value in build.items()})
    record_device_health(store, device, health, heartbeat)

    current = attach_host_health(store, device, device.to_host_status(), now=heartbeat)
    assert current.host_build.model_dump() == build

    newer = heartbeat + timedelta(seconds=1)
    without_build = device.model_copy(update={"last_heartbeat_at": newer})
    assert attach_host_health(store, without_build, without_build.to_host_status(), now=newer).host_build is None
    stale = heartbeat + timedelta(seconds=DEFAULT_HEARTBEAT_STALE_S + 1)
    assert attach_host_health(store, device, device.to_host_status(), now=stale).host_build is None


def test_overdue_channel_update_blocks_new_placement_until_host_updates():
    from hypermesh_service.fleet_health import FleetHealthAccess, fleet_health_report

    store = new_seeded_store()
    device = _arm(store, age_s=1)
    now = _now()
    store.host_channel_builds["test"] = (208, now - store.host_update_grace - timedelta(seconds=1))
    record_device_health(store, device, AgentHealth(build_channel="test", build_number=207), now)

    def listed():
        return device.id in {host.id for host in list_renter_host_devices(store, device.tenant_id)}

    assert not listed()
    evaluate_fleet_alerts(store, now=now)
    alert, = _open(store, device.id, FleetAlertKind.BUILD_DRIFT)
    assert "installed build 207, available build 208" in alert.detail
    with pytest.raises(HTTPException, match="host_update_overdue"):
        _enqueue_lease_start(store, _lease(device, status=LeaseStatus.PAID))
    access = FleetHealthAccess(fleet_wide=False, host_org_id=device.host_org_id)
    report = fleet_health_report(store, device.tenant_id, access, now=now)
    row = next(row for row in report.devices if row.device_id == device.id)
    assert row.host_update is not None and row.host_update.update_overdue
    assert (row.host_update.installed_build, row.host_update.latest_build) == (207, 208)

    record_device_health(store, device, AgentHealth(build_channel="test", build_number=208), now)
    assert listed()

    evaluate_fleet_alerts(store, now=now)
    assert not _open(store, device.id, FleetAlertKind.BUILD_DRIFT)


@pytest.mark.asyncio
async def test_update_grace_is_channel_specific_and_source_outage_preserves_snapshot():
    from types import SimpleNamespace
    from hypermesh_service.updates.freshness import host_update_status, refresh_channel_builds
    from hypermesh_service.updates.source import UpdateSourceUnavailable

    store = new_seeded_store()
    published = _now()
    deadline = published + store.host_update_grace

    class Source:
        async def channel_build(self, channel):
            if channel == "prod":
                return (12, published)
            raise UpdateSourceUnavailable("storage_unreachable")

    store.host_channel_builds["test"] = (208, published)
    await refresh_channel_builds(store, Source())
    host = SimpleNamespace(build_channel="test", build_number=207)
    before = host_update_status(store, host, now=deadline - timedelta(microseconds=1))
    assert before["latest_build"] == 208 and not before["update_overdue"]
    assert host_update_status(store, host, now=deadline)["update_overdue"]
    host.build_channel = "prod"
    assert not host_update_status(store, host, now=deadline)["update_overdue"]


@pytest.mark.asyncio
async def test_halo_heartbeat_waits_for_shared_maintenance_release(
    http_client, app, tenant_headers, monkeypatch
):
    from unittest.mock import AsyncMock, Mock

    from hypermesh_service import certification_shape_registry
    from hypermesh_service.shared_capacity import SharedCapacity

    device_id, secret = await _enroll(
        http_client, tenant_headers, serial="HALO-RECOVERY", host_org_id=FYBER_HOST_ORG_ID,
    )
    store = app.state.hm_store
    devices = store.devices_for(MARKETPLACE_TENANT_ID)
    key = uuid.UUID(device_id)
    devices[key] = devices[key].model_copy(update={
        "host_name": "halo395-1", "serial": "managed-fleet:shared:halo395-1",
        "class_id": "amd-ryzen-ai-max-395", "hardware_shape_signature": "sha256:" + "a" * 64,
        "reboot_required": True, "path_b_state": PathBState.UNCERTIFIED,
    })
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    monkeypatch.setattr(certification_shape_registry, "approved", AsyncMock(return_value=True))
    authority = SharedCapacity({(MARKETPLACE_TENANT_ID, key)}, Mock())
    monkeypatch.setattr(store, "shared_capacity", authority)
    read = Mock(side_effect=[[(False,)], HTTPException(503, "unavailable"), [(True,)]])
    monkeypatch.setattr(authority, "_read", read)
    for due in (False, False, True):
        response = await http_client.post(
            "/api/v1/hypermesh/agent/heartbeat",
            headers=agent_headers(tenant_headers, secret),
            json={"device_id": device_id, "environment_hash": "sha256:" + "b" * 64},
        )
        assert response.status_code == 200, response.text
        assert response.json()["native_certification_due"] is due
        assert not response.json()["reboot_certification_current"]
    assert read.call_count == 3
