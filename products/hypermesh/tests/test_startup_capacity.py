"""Read-only startup inventory using real in-memory placement and certification."""
import asyncio
from datetime import UTC, datetime, timedelta
from io import BytesIO
import json
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from hypermesh_service import startup_capacity as capacity
from hypermesh_service.startup_lease import ISSUER

TENANT = capacity.TENANT
CATALOG = capacity.CATALOGS[0]
INPUT = {"hosts": list(capacity.HOSTS), "catalogs": list(capacity.CATALOGS)}
STATES = dict(marketplace="active", primary="present", owner="bound", startup="absent")
ENV = dict(HYPERMESH_DEPLOYMENT_TIER="test", KEYCLOAK_ISSUER=ISSUER,
           DATABASE_URL="postgresql+psycopg://plane_runtime@postgres:5432/plane")


@pytest.fixture
def rows():
    now = datetime.now(UTC)
    device = uuid4()
    profile = "sha256:" + "a" * 64
    data = {table: {} for table in capacity.TABLES}
    data["devices"]["host"] = dict(
        id=device, tenant_id=TENANT, class_id="agx-large", host_org_id=uuid4(),
        serial="private-serial", host_name="agx64-1", host_type="model", enrolled=True,
        path_a=dict(sku="fixture", vendor="fixture", module="fixture", identity="private"),
        path_b_state="green", sell_state="selling", created_at=now, last_heartbeat_at=now,
        last_path_b_at=now, observed_environment_hash=profile, certified_environment_hash=profile,
        loaded_catalog_id=CATALOG, loaded_instance_state="green",
    )
    data["device_health"]["host"] = dict(
        device_id=device, tenant_id=TENANT, received_at=now,
        build_channel="test", build_commit="a" * 40, build_number=101, build_version="0.0.101",
    )
    data["catalog"][CATALOG] = dict(
        id=CATALOG, tenant_id=TENANT, artifact_name="test", class_id="agx-large",
        certified=True, per_1k_token_cents=1, loaded_hour_min_cents=1,
    )
    data["scorecards"]["card"] = dict(
        id=uuid4(), device_id=device, tenant_id=TENANT, catalog_id=CATALOG, class_id="agx-large",
        serial="private-serial", image_hash="image", runtime="runtime", prompt_pack="pack",
        sustained=True, recorded_at=now, environment_hash=profile,
    )
    data["tunnels"]["test"] = dict(
        id=uuid4(), tenant_id=TENANT, device_id=device, lease_id=None, created_at=now,
        assigned_gateway_id=uuid4(), status="allocated", ack_applied=True, client_address="private",
        endpoint="private", server_public_key="private", peer_public_key="private", allowed_ips="private",
    )
    return data


def test_declared_slot_exclusion_survives_another_candidate(rows, monkeypatch):
    from hypermesh_service import managed_lab_fixture

    monkeypatch.setenv("PLANE_TEST_MANAGED_LABS", "enabled")
    monkeypatch.setattr(managed_lab_fixture, "aliases", lambda: ["agx64-1", "j4012-1"])
    host = rows["devices"]["host"]
    host["host_name"] = "another"
    slot = dict(host, id=uuid4(), lab=True, host_org_id=capacity.PRIMARY, host_name="agx64-1",
                serial="managed-fleet:shared:agx64-1", sell_state="off", path_b_state="uncertified",
                last_path_b_at=None, certified_environment_hash=None)
    rows["devices"]["slot"] = slot
    rows["device_health"]["slot"] = dict(rows["device_health"]["host"], device_id=slot["id"])
    store = capacity.HypermeshStore(capacity.Inventory(rows, set()))
    output = capacity.report(store, STATES, fleet=True)
    assert f"TEST capacity fleet {CATALOG} candidate" in output
    assert "TEST peer agx-large tunnel_unallocated none" in output
    assert "TEST peer nx-volume" not in output
    assert f"TEST placement nx-volume {capacity.CATALOGS[1]} missing" in output
    assert (f"TEST placement agx-large {CATALOG} uncertified uncertified unobserved "
            "off clear unpaired idle pending not_selling") in output
    for value in ("private", str(slot["id"]), slot["serial"], slot["observed_environment_hash"]):
        assert value not in output
    assert "TEST placement" not in capacity.report(store, STATES)


@pytest.mark.parametrize("kind,status,stage", [
    ("PATH_B", "PENDING", "first_pending"), ("PATH_B", "FAILED", "first_failed"),
    ("PATH_B", "PASSED", "first_passed"), ("COMPACT_CERT", "PENDING", "reference_bound"),
])
def test_reference_stage_only_uses_matching_sustained_assignments(kind, status, stage):
    from hypermesh_service.domain.models import JobKind, JobStatus

    store = MagicMock()
    host = SimpleNamespace(id=uuid4(), observed_environment_hash="current")
    job = SimpleNamespace(device_id=host.id, catalog_id=CATALOG, suite_id="sustained-decode-v3",
                          environment_hash="current", created_at=datetime.now(UTC),
                          kind=JobKind[kind], status=JobStatus[status])
    store.jobs_for.return_value = {"job": job}
    assert capacity.reference_stage(store, host, CATALOG) == stage
    job.environment_hash = "old"
    assert capacity.reference_stage(store, host, CATALOG) == "unobserved"


def test_disk_rejection_drops_raw_capacity_values():
    assert capacity.renter_reason("lab_pull skipped: host disk free space 123 bytes") == "disk_insufficient"
    assert capacity.renter_reason("lab_pull skipped: health.disk_free_bytes is absent") == "disk_unknown"
    assert capacity.renter_reason("private detail") == "other_exclusion"


def observe(rows, reserved=()):
    store = capacity.HypermeshStore(capacity.Inventory(rows, set(reserved)))
    return capacity.report(store, STATES).splitlines()[0].split()[-1]


@pytest.mark.parametrize(("table", "key", "changes", "expected"), [
    ("devices", "host", {"archived_at": datetime.now(UTC)}, "missing"),
    ("devices", "host", {"enrolled": False}, "not_enrolled"),
    ("devices", "host", {"last_heartbeat_at": None}, "heartbeat_missing"),
    ("devices", "host", {"last_heartbeat_at": datetime.now(UTC) - timedelta(hours=1)}, "stale"),
    ("devices", "host", {"sell_state": "paused"}, "paused"),
    ("devices", "host", {"admin_selling_hold": True}, "ineligible"),
    ("devices", "host", {"reboot_required": True}, "ineligible"),
    ("devices", "host", {"certified_environment_hash": None}, "uncertified"),
    ("device_health", "host", {"build_channel": "prod"}, "wrong_channel"),
    ("catalog", CATALOG, {"class_id": "nx-volume"}, "class_mismatch"),
    ("scorecards", "card", {"sustained": False}, "uncertified"),
    ("tunnels", "test", {"ack_applied": False}, "tunnel_pending"),
    ("tunnels", "test", {"expires_at": datetime.now(UTC) - timedelta(minutes=1)}, "tunnel_pending"),
])
def test_readiness(rows, table, key, changes, expected):
    rows[table][key].update(changes)
    assert observe(rows) == expected


def test_reservation_duplicate_and_missing_tunnel(rows):
    assert observe(rows, [rows["devices"]["host"]["id"]]) == "occupied"
    rows["tunnels"].clear()
    assert observe(rows) == "tunnel_pending"
    rows["devices"]["other"] = dict(rows["devices"]["host"], id=uuid4(), host_name="AGX64-1")
    assert observe(rows) == "ambiguous"


def test_only_marketplace_snapshot_is_read(rows, monkeypatch):
    engine, session, source = MagicMock(), MagicMock(), MagicMock()
    monkeypatch.setattr(capacity, "create_engine", engine)
    monkeypatch.setattr(capacity, "Session", session)
    monkeypatch.setattr(capacity, "SqlPersistSession", source)
    source.return_value.load_rows_snapshot.return_value = rows
    source.return_value.reserved_lab_devices.return_value = set()
    with pytest.raises(ValueError):
        capacity.snapshot(ENV | {"HYPERMESH_DEPLOYMENT_TIER": "production"})
    engine.assert_not_called()
    session.return_value.__enter__.return_value.scalar.side_effect = [True, 1, capacity.PRIMARY, None]
    store, states = capacity.snapshot(ENV)
    assert states == STATES
    assert "default_transaction_read_only=on" in engine.call_args.kwargs["connect_args"]["options"]
    source.return_value.load_rows_snapshot.assert_called_once_with(capacity.TABLES, TENANT)
    source.return_value.reserved_lab_devices.assert_called_once_with(TENANT)
    session.return_value.__exit__.assert_called_once()
    engine.return_value.dispose.assert_called_once()
    assert isinstance(store._persist, capacity.Inventory)
    assert capacity.report(store, STATES).splitlines()[0].endswith(" candidate")
    assert len(source.return_value.method_calls) == 2


def test_output_is_fixed_and_bounded(rows, monkeypatch, capsys):
    monkeypatch.setattr(capacity, "snapshot", lambda _: (capacity.HypermeshStore(capacity.Inventory(rows, set())), STATES))
    monkeypatch.setattr(capacity.sys, "stdin", SimpleNamespace(buffer=BytesIO(json.dumps(INPUT).encode())))
    capacity.main()
    captured = capsys.readouterr()
    expected = [f"TEST capacity {host} {catalog} missing" for host in INPUT["hosts"] for catalog in INPUT["catalogs"]]
    expected[0] = f"TEST capacity AGX64-1 {CATALOG} candidate"
    assert captured.out.splitlines()[:6] == expected
    assert len(captured.out.splitlines()) == 19
    assert "private" not in captured.out
    assert str(TENANT) not in captured.out
    assert not captured.err


@pytest.mark.parametrize("raw", [b"{}", b"x" * 1025, b'{"hosts":[],"hosts":[]}', json.dumps(INPUT).encode()])
def test_failure_does_not_expose_inputs(raw, monkeypatch, capsys):
    snapshot = MagicMock(side_effect=ValueError("private-serial"))
    monkeypatch.setattr(capacity, "snapshot", snapshot)
    monkeypatch.setattr(capacity.sys, "stdin", SimpleNamespace(buffer=BytesIO(raw)))
    with pytest.raises(SystemExit) as failure:
        capacity.main()
    assert failure.value.code == "TEST capacity unavailable"
    assert snapshot.call_count == int(raw == json.dumps(INPUT).encode())
    assert not capsys.readouterr().out


def test_missing_hosts_do_not_mask_catalog(rows):
    rows["devices"].clear()
    store = capacity.HypermeshStore(capacity.Inventory(rows, set()))
    output = capacity.report(store, STATES)
    assert output.count(" missing\n") == 6
    assert "TEST inventory fleet empty" in output
    assert "TEST inventory host/AGX64-1 absent" in output
    assert f"TEST inventory catalog/{CATALOG} certified" in output
    assert f"TEST inventory catalog/{capacity.CATALOGS[1]} absent" in output


def test_host_identity_independent_of_catalog(rows):
    rows["catalog"].clear()
    rows["devices"]["host"]["host_org_id"] = capacity.PRIMARY
    store = capacity.HypermeshStore(capacity.Inventory(rows, set()))
    output = capacity.report(store, STATES)
    assert "TEST inventory host/AGX64-1 enrolled" in output
    assert "TEST inventory org/AGX64-1 primary" in output
    assert f"TEST inventory catalog/{CATALOG} absent" in output


def test_mismatch_never_selects_another_tenant(rows, monkeypatch):
    monkeypatch.setattr(capacity, "MARKETPLACE_TENANT_ID", uuid4())
    session = MagicMock()
    session.scalar.side_effect = [None, uuid4(), False]
    states = capacity.bindings(session)
    assert states == dict(marketplace="mismatch", primary="absent", owner="different_org", startup="inactive")
    assert session.scalar.call_args_list[0].args[1]["tenant"] == TENANT
    assert session.scalar.call_args_list[-1].args[1]["tenant"] == capacity.STARTUP_TENANT
    store = capacity.HypermeshStore(capacity.Inventory(rows, set()))
    assert " candidate" not in capacity.report(store, states)


@pytest.mark.parametrize("grant,expected", [(None, "grant_needed"), ("redacted", "grant_pending")])
def test_pending_lab_without_host_name(rows, grant, expected):
    host = rows["devices"]["host"]
    host.update(serial="managed-fleet:shared:agx64-1", host_name=None, enrolled=False,
                host_org_id=capacity.PRIMARY, enroll_token_prefix=grant)
    rows["catalog"][CATALOG]["benchmark_revision"] = uuid4()
    store = capacity.HypermeshStore(capacity.Inventory(rows, set()))
    devices = list(store.devices_for(TENANT).values())
    lines = list(capacity.lab_report(store, devices, ["agx64-1", "halo395-1"], now=datetime.now(UTC)))
    assert len(lines) == 12
    assert "TEST heartbeat agx-large unavailable" in lines
    assert f"TEST lab agx-large {expected}" in lines
    assert "TEST lab amd-ryzen-ai-max-395 missing" in lines
    assert "TEST lab nx-volume undeclared" in lines
    assert f"TEST lab {CATALOG} registered" in lines
    assert f"TEST lab {capacity.CATALOGS[1]} no_revision" in lines
    assert not any("redacted" in line or "agx64" in line for line in lines)
    assert capacity.lab_state(devices * 2, "agx64-1", "agx-large") == "ambiguous"
    assert capacity.lab_state(devices, "agx64-1", "nx-volume") == "conflict"


@pytest.mark.parametrize("condition,expected", [
    ("ready", "candidate"), ("empty", "unavailable"), ("held", "unavailable"),
    ("inactive", "unavailable"), ("uncertified", "unavailable"), ("pending", "tunnel_pending"),
])
def test_fleet_request(rows, condition, expected, monkeypatch, capsys):
    host = rows["devices"]["host"]
    host["host_name"] = "private-future-name"
    reserved = {host["id"]} if condition == "held" else set()
    if condition == "empty":
        rows["devices"].clear()
    if condition == "uncertified":
        rows["catalog"][CATALOG]["certified"] = False
    if condition == "pending":
        rows["tunnels"].clear()
    store = capacity.HypermeshStore(capacity.Inventory(rows, reserved))
    states = dict(marketplace="inactive" if condition == "inactive" else "active", startup="absent")
    snapshot = MagicMock(return_value=(store, states))
    monkeypatch.setattr(capacity, "snapshot", snapshot)
    raw = json.dumps({"catalogs": capacity.CATALOGS}).encode()
    monkeypatch.setattr(capacity.sys, "stdin", SimpleNamespace(buffer=BytesIO(raw)))
    capacity.main()
    snapshot.assert_called_once_with(capacity.os.environ, fleet=True)
    output = capsys.readouterr().out
    assert f"TEST capacity fleet {CATALOG} {expected}" in output
    assert len(output.splitlines()) == 7
    assert "private" not in output and str(host["id"]) not in output


def test_delegation_bindings_only_declared_active_organizations():
    renter, control = capacity.SCOPES.values()
    env = ENV | {"PLANE_TEST_MARKETPLACE_FIXTURE": f"{TENANT},{capacity.PRIMARY}",
                 "PLANE_TEST_GATEWAY_CONTROL": f"{control.tenant},{control.organization}"}
    session = MagicMock()
    assert not capacity.delegation_bindings(session, env | {"PLANE_TEST_GATEWAY_CONTROL": str(uuid4())})
    session.execute.assert_not_called()
    session.scalar.side_effect = [1, None]
    assert capacity.delegation_bindings(session, env) == {renter}
    assert [call.args[1] for call in session.scalar.call_args_list] == [
        {"tenant": scope.tenant, "org": scope.organization} for scope in (renter, control)]


@pytest.mark.parametrize("condition", ["ready", "first", "legacy", "held", "different_org", "inactive", "wrong_catalog"])
def test_delegated_placement_is_scoped_to_marketplace(rows, condition):
    from dataclasses import replace

    renter, control = capacity.SCOPES.values()
    host = rows["devices"]["host"]
    if condition == "legacy":
        host["sell_state"] = "n/a"
    if condition == "first":
        rows["tunnels"].clear()
    if condition != "different_org":
        host["host_org_id"] = capacity.PRIMARY
    reserved = {host["id"]} if condition == "held" else set()
    store = capacity.HypermeshStore(capacity.Inventory(rows, reserved))
    recipients = {control} if condition == "inactive" else {renter, control}
    if condition == "wrong_catalog":
        recipients = {replace(control, catalog=renter.catalog, hardware=renter.hardware)}
    states = dict(marketplace="active", startup="active", recipients=recipients)
    output = capacity.report(store, states, fleet=True)
    assert ("TEST delegation renter candidate" in output) == (condition in ("ready", "legacy"))
    if condition == "first":
        assert "TEST delegation renter unavailable" in output
        assert list(capacity.delegated_candidates(
            store, renter, recipients, {host["id"]}, {host["id"]: {renter.catalog}}, datetime.now(UTC),
        )) == [host["id"]]
    assert "TEST delegation control candidate" not in output
    assert str(host["id"]) not in output and str(renter.tenant) not in output
    assert "private" not in output


@pytest.mark.parametrize("approval,status", [(None, "absent"), (False, "observed"), (True, "approved")])
def test_shape_inventory_uses_declared_marketplace_slots_only(rows, monkeypatch, approval, status):
    from hypermesh_service import managed_lab_fixture

    alias = "agx64-1"
    signature = "sha256:" + "e" * 64
    host = rows["devices"]["host"]
    host.update(serial="managed-fleet:shared:" + alias, host_org_id=capacity.PRIMARY,
                hardware_shape_signature=signature)
    monkeypatch.setenv("PLANE_TEST_MANAGED_LABS", json.dumps([alias]))
    monkeypatch.setattr(managed_lab_fixture, "aliases", lambda: [alias])
    session = MagicMock()
    session.scalar.return_value = approval
    shapes = capacity.shape_inventory(session, rows["devices"])
    assert shapes == {"agx-large": status}
    query, params = session.scalar.call_args.args
    assert str(query).strip().startswith("SELECT approved_at IS NOT NULL")
    assert params == {"tenant": TENANT, "signature": signature}
    store = capacity.HypermeshStore(capacity.Inventory(rows, set()))
    states = dict(STATES, shapes=shapes)
    output = capacity.report(store, states, fleet=True)
    assert [line for line in output.splitlines() if line.startswith("TEST shape")] == [
        f"TEST shape agx-large {status}"
    ]
    assert signature not in output and alias not in output
    assert "shape" not in capacity.report(store, states)
    session.reset_mock()
    for change in (dict(enrolled=False), dict(hardware_shape_signature=None),
                   dict(host_org_id=uuid4()), dict(tenant_id=uuid4()), dict(serial="other")):
        assert capacity.shape_inventory(session, {"host": host | change}) == {"agx-large": "absent"}
    assert capacity.shape_inventory(session, {"first": host, "second": dict(host, id=uuid4())}) == {
        "agx-large": "absent"
    }
    session.scalar.assert_not_called()

@pytest.mark.parametrize("age,expected", [(None, "missing"), (0, "current"), (180, "current"),
                                          (181, "stale"), (-1, "future")])
def test_lab_heartbeat_freshness(rows, age, expected):
    now = datetime.now(UTC)
    host = rows["devices"]["host"]
    host.update(serial="managed-fleet:shared:agx64-1", host_org_id=capacity.PRIMARY,
                last_heartbeat_at=None if age is None else now - timedelta(seconds=age))
    store = capacity.HypermeshStore(capacity.Inventory(rows, set()))
    devices = list(store.devices_for(TENANT).values())
    lines = list(capacity.lab_report(store, devices, ["agx64-1"], now=now))
    assert f"TEST heartbeat agx-large {expected}" in lines
    assert "TEST heartbeat nx-volume unavailable" in lines
    duplicate = list(capacity.lab_report(store, devices * 2, ["agx64-1"], now=now))
    assert "TEST heartbeat agx-large unavailable" in duplicate
    assert str(host["id"]) not in " ".join(lines)


@pytest.mark.parametrize("failure", [None, "stale", "replaced", "future", "undeclared", "unavailable"])
def test_sustained_lab_heartbeats(rows, monkeypatch, capsys, failure):
    from hypermesh_service import lab_heartbeat_windows as windows

    now = datetime.now(UTC)
    clock = SimpleNamespace(now=lambda tz: now)
    waits = []

    def advance(seconds):
        nonlocal now
        waits.append(seconds)
        now += timedelta(seconds=seconds)

    template = rows["devices"].pop("host")
    for alias, hardware in windows.CLASSES.items():
        rows["devices"][alias] = dict(template, id=uuid4(), class_id=hardware, lab=True,
                                     host_name=alias, host_org_id=capacity.PRIMARY,
                                     serial="managed-fleet:shared:" + alias)

    def read(env):
        if failure == "unavailable":
            raise RuntimeError("private failure")
        for host in rows["devices"].values():
            host["last_heartbeat_at"] = now - timedelta(seconds=5)
        if len(waits) == 2:
            mac = rows["devices"]["macmini-1"]
            if failure == "replaced":
                mac["id"] = uuid4()
            if failure == "stale":
                mac["last_heartbeat_at"] = now - timedelta(seconds=181)
            if failure == "future":
                mac["last_heartbeat_at"] = now + timedelta(seconds=10)
        return capacity.HypermeshStore(capacity.Inventory(rows, set())), STATES

    monkeypatch.setattr(windows, "datetime", clock)
    monkeypatch.setattr(windows, "time", SimpleNamespace(sleep=advance))
    monkeypatch.setattr(windows, "aliases", lambda: [] if failure == "undeclared" else windows.CLASSES)
    monkeypatch.setattr(capacity, "snapshot", read)
    if failure:
        with pytest.raises(SystemExit) as error:
            windows.main()
        assert "private" not in str(error.value)
    else:
        windows.main()
    output = capsys.readouterr().out
    if failure in ("unavailable", "undeclared"):
        assert not output and not waits
    else:
        assert waits == [181, 181]
        assert output.count("TEST heartbeat window ") == 10
        assert f"window 2 macmini-1 {failure or 'current'}" in output
    assert ("windows complete" in output) == (failure is None)
    assert all(str(host["id"]) not in output for host in rows["devices"].values())


def test_first_lease_waits_for_tunnel_before_activation(rows, monkeypatch):
    import asyncio
    from hypermesh_service import startup_delegation as delegation
    from hypermesh_service.domain.models import LeaseStatus

    host = rows["devices"]["host"]
    host["host_org_id"] = capacity.PRIMARY
    rows["tunnels"].clear()
    store = capacity.HypermeshStore(capacity.Inventory(rows, set()))
    now = datetime.now(UTC)
    row = delegation.contract("renter", host["id"], now)
    bound = {capacity.SCOPES["renter"]}
    certified = {host["id"]: {row.catalog_id}}
    monkeypatch.setattr(delegation, "enabled", lambda: True)
    monkeypatch.setattr(delegation, "recipients", lambda _: bound)
    monkeypatch.setattr(delegation, "certified_catalog_ids_by_device", lambda *_: certified)
    assert delegation.still_eligible(store, row, bound, certified, now)
    starting = row.model_copy(update={"status": LeaseStatus.STARTING})
    assert delegation.still_eligible(store, starting, bound, certified, now)
    assert not asyncio.run(delegation.authorized(store, starting, now))
    active = row.model_copy(update={"status": LeaseStatus.ACTIVE})
    assert not delegation.still_eligible(store, active, bound, certified, now)


def test_capacity_probe_requires_exact_fresh_scoped_discovery(monkeypatch):
    from hypermesh_service import capacity_readiness as probe

    monkeypatch.setattr(probe, "aliases", lambda: list(probe.CLASSES))
    now = datetime.now(UTC)
    labs = {name: (uuid4(), now, "current") for name in probe.CLASSES}
    monkeypatch.setattr(probe.lab_heartbeat_windows, "sample", lambda: (now, 180, labs))
    pool = MagicMock(database_source=True)
    db = pool.engine.begin.return_value.__enter__.return_value
    rows = [(TENANT, device) for device, _, _ in labs.values()]
    db.scalar.return_value = True
    query = db.execute.return_value.all
    query.return_value = rows[::-1]
    assert probe.outcome(pool) == "ready"
    db.scalar.side_effect = [True, "denied", True, "ready"]
    assert probe.outcome(pool, maintenance=True) == "denied"
    assert probe.outcome(pool, maintenance=True) == "ready"
    db.scalar.side_effect = None
    assert str(db.execute.call_args_list[0].args[0]) == "SET TRANSACTION READ ONLY"
    for invalid in (rows[:-1], rows + rows[:1], rows[1:] + rows[1:2], [(uuid4(), rows[0][1]), *rows[1:]]):
        query.return_value = invalid
        assert probe.outcome(pool) == "scope"
    query.return_value = rows
    db.scalar.return_value = False
    assert probe.outcome(pool) == "scope"
    db.scalar.return_value = True
    labs[next(iter(labs))] = (rows[0][1], now - timedelta(seconds=181), "current")
    assert probe.outcome(pool) == "scope"


def test_capacity_probe_local_only(monkeypatch):
    from hypermesh_service import capacity_readiness as probe

    request = MagicMock()
    request.client.host = "127.0.0.1"
    request.headers = {"host": "127.0.0.1:8000"}
    check = MagicMock(return_value="ready")
    monkeypatch.setattr(probe, "outcome", check)
    assert asyncio.run(probe.readiness(request)).status_code == 204
    check.side_effect = RuntimeError("private")
    response = asyncio.run(probe.readiness(request))
    assert response.status_code == 503 and not response.body
    request.headers["forwarded"] = "private"
    assert asyncio.run(probe.readiness(request)).status_code == 404
    del request.headers["forwarded"]
    request.client.host = "192.0.2.1"
    assert asyncio.run(probe.readiness(request)).status_code == 404
    assert check.call_count == 2

def test_maintenance_probe_is_separate_and_local(monkeypatch):
    from hypermesh_service import capacity_readiness as probe

    request = MagicMock()
    request.client.host = "127.0.0.1"
    request.headers = {"host": "127.0.0.1:8000"}
    check = MagicMock(side_effect=["denied", "ready", RuntimeError("private")])
    monkeypatch.setattr(probe, "outcome", check)
    denied = asyncio.run(probe.maintenance_readiness(request))
    assert denied.status_code == 503 and denied.headers["X-Test-Maintenance"] == "denied"
    assert check.call_args.args == (request.app.state.hm_store.shared_capacity,)
    assert check.call_args.kwargs["maintenance"] is True
    assert asyncio.run(probe.maintenance_readiness(request)).status_code == 204
    failure = asyncio.run(probe.maintenance_readiness(request))
    assert failure.body == b"" and failure.headers["X-Test-Maintenance"] == "unavailable"
    request.headers["forwarded"] = "external"
    assert asyncio.run(probe.maintenance_readiness(request)).status_code == 404
    assert check.call_count == 3


@pytest.mark.parametrize("change,stage", [
    ({}, "ready"),
    ({"ack_applied": False}, "ack_pending"),
    ({"assigned_gateway_id": None}, "gateway_unassigned"),
    ({"expires_at": datetime.now(UTC) - timedelta(seconds=5)}, "expired"),
])
def test_managed_peer_stage(rows, change, stage):
    rows["tunnels"]["test"].update(change)
    store = capacity.HypermeshStore(capacity.Inventory(rows, set()))
    device = next(iter(store.devices_for(TENANT).values()))
    now = datetime.now(UTC)
    status = capacity.host_status(store, device, now)
    assert capacity.peer_stage(store, device, status, now) == stage
    assert bool(capacity.tunnel_ready(store, device, status, now)) == (stage == "ready")


@pytest.mark.parametrize("name", ["renter", "control"])
@pytest.mark.parametrize("phase", ["PAID", "STARTING", "ACTIVE"])
def test_delegation_pairs_current_heartbeat_with_current_health(rows, name, phase):
    from hypermesh_service import startup_delegation as delegation
    from hypermesh_service.domain.models import LeaseStatus

    scope = capacity.SCOPES[name]
    host = rows["devices"]["host"]
    host.update(host_org_id=capacity.PRIMARY, class_id=scope.hardware, loaded_catalog_id=scope.catalog)
    rows["catalog"] = {scope.catalog: dict(rows["catalog"][CATALOG], id=scope.catalog, class_id=scope.hardware)}
    store = capacity.HypermeshStore(capacity.Inventory(rows, set()))
    device = host["id"]
    observed = host["last_heartbeat_at"]
    row = delegation.contract(name, device, observed).model_copy(update={"status": LeaseStatus[phase]})
    certified = {device: {scope.catalog}}
    # Simulate another replica recording health while this worker awaits
    # the other Host's physical reservation. The local cache is one beat behind.
    previous = observed - timedelta(seconds=1)
    current = store.device_health[TENANT][device]
    store.device_health[TENANT][device] = current.model_copy(update={"received_at": previous})
    assert delegation.still_eligible(store, row, {scope}, certified, previous)
    assert store.device_health[TENANT][device].received_at == observed

    # A matching cache cannot mask missing health in the durable snapshot.
    store._persist.delete("device_health", TENANT, "host")
    assert not delegation.still_eligible(store, row, {scope}, certified, observed)


@pytest.mark.parametrize("name", ["renter", "control"])
@pytest.mark.parametrize("phase", ["STARTING", "ACTIVE"])
def test_gateway_grant_uses_post_snapshot_clock(rows, monkeypatch, name, phase):
    import asyncio
    from unittest.mock import AsyncMock

    from hypermesh_service import startup_delegation as delegation
    from hypermesh_service.domain.models import LeaseStatus

    scope = capacity.SCOPES[name]
    host = rows["devices"]["host"]
    host.update(host_org_id=capacity.PRIMARY, class_id=scope.hardware, loaded_catalog_id=scope.catalog)
    rows["catalog"] = {scope.catalog: dict(rows["catalog"][CATALOG], id=scope.catalog, class_id=scope.hardware)}
    observed = host["last_heartbeat_at"]
    lease = delegation.contract(name, host["id"], observed).model_copy(update={"status": LeaseStatus[phase]})
    tunnel = rows["tunnels"]["test"]
    tunnel["lease_id"] = lease.id
    store = capacity.HypermeshStore(capacity.Inventory(rows, set()))
    monkeypatch.setattr(delegation, "enabled", lambda: True)
    monkeypatch.setattr(delegation, "recipients", lambda _: {scope})
    monkeypatch.setattr(delegation, "certified_catalog_ids_by_device", lambda *_: {host["id"]: {scope.catalog}})
    monkeypatch.setattr(store, "primary_gateway", lambda _: SimpleNamespace(id=tunnel["assigned_gateway_id"]))
    monkeypatch.setattr(delegation, "owns", AsyncMock(return_value=True))

    # A heartbeat landed while the sweep or ticket pull was processing another Host.
    started = observed - timedelta(seconds=1)
    assert asyncio.run(delegation.authorized(store, lease, started))
    assert not asyncio.run(delegation.authorized(store, lease, lease.contract_until))
    delegation.owns.return_value = False
    assert not asyncio.run(delegation.authorized(store, lease, started))


@pytest.mark.parametrize("name", ["renter", "control"])
@pytest.mark.parametrize("case", [
    "recover", "denied", "stale_peer", "missing_handshake", "expired_window",
    "revoked", "different_lease", "unacknowledged", "lost_reservation",
])
def test_active_delegation_restart_sync(rows, monkeypatch, name, case):
    import asyncio
    from unittest.mock import AsyncMock

    from hypermesh_service import leases, startup_delegation as delegation
    from hypermesh_service.domain.models import LeaseStatus

    scope = capacity.SCOPES[name]
    host = rows["devices"]["host"]
    host.update(host_org_id=capacity.PRIMARY, class_id=scope.hardware, loaded_catalog_id=scope.catalog)
    rows["catalog"] = {scope.catalog: dict(rows["catalog"][CATALOG], id=scope.catalog, class_id=scope.hardware)}
    now = host["last_heartbeat_at"]
    row = delegation.contract(name, host["id"], now).model_copy(update={"status": LeaseStatus.ACTIVE})
    tunnel = rows["tunnels"]["test"]
    tunnel.update(lease_id=row.id, ack_applied=case != "unacknowledged")
    if case == "different_lease":
        tunnel["lease_id"] = uuid4()
    if case == "revoked":
        tunnel["revoked_at"] = now
    health = rows["device_health"]["host"]
    health.update(last_sync_error_class="http_5xx", last_sync_http_status=502,
                  handshake_age_s=5, sync_error_since=now - timedelta(seconds=10))
    if case == "denied":
        health.update(last_sync_error_class="http_4xx", last_sync_http_status=403)
    if case == "expired_window":
        health["sync_error_since"] = now - timedelta(seconds=300)
    if case == "stale_peer":
        health["handshake_age_s"] = 301
    if case == "missing_handshake":
        health["handshake_age_s"] = None

    # A fresh replica has only the persisted heartbeat and tunnel to work from.
    persisted = capacity.Inventory(rows, set())
    store = capacity.HypermeshStore(persisted)
    store.shared_capacity = MagicMock()
    certified = {host["id"]: {scope.catalog}}
    monkeypatch.setattr(store, "primary_gateway", lambda _: SimpleNamespace(id=tunnel["assigned_gateway_id"]))
    monkeypatch.setattr(delegation, "enabled", lambda: True)
    monkeypatch.setattr(delegation, "recipients", lambda _: {scope})
    monkeypatch.setattr(delegation, "certified_catalog_ids_by_device", lambda *_: certified)
    monkeypatch.setattr(delegation, "owns", AsyncMock(return_value=case != "lost_reservation"))
    stop = AsyncMock()
    monkeypatch.setattr(leases, "fail_lease", stop)
    asyncio.run(delegation.maintain(store, row, {scope}, certified, now))
    assert not asyncio.run(delegation.authorized(store, row, now))
    if case != "recover":
        stop.assert_awaited_once_with(store, TENANT, row.id, reason="test_delegation_closed",
                                      stop_before_settlement=True)
        return
    stop.assert_not_awaited()
    assert not delegation.still_eligible(store, row, {scope}, certified, now)
    assert not delegation.still_eligible(store, row, {scope}, certified, row.contract_until, retaining=True)
    health.update(last_sync_error_class=None, last_sync_http_status=None, sync_error_since=None)
    persisted.rows["device_health"][str(TENANT)]["host"] = health
    assert asyncio.run(delegation.authorized(store, row, now))


def test_probe_deadline_does_not_queue_or_reuse_a_late_result(monkeypatch):
    from threading import Event
    from hypermesh_service import capacity_readiness as probe

    request = MagicMock()
    request.client.host = "127.0.0.1"
    request.headers = {"host": "127.0.0.1:8000"}
    release = Event()

    def stalled(*args, **kwargs):
        release.wait(5)
        return "ready"

    async def exercise():
        monkeypatch.setattr(probe, "_TIMEOUT", 0.05)
        check = MagicMock(side_effect=stalled)
        monkeypatch.setattr(probe, "outcome", check)
        try:
            expired = await probe.maintenance_readiness(request)
            assert expired.status_code == 503 and expired.body == b""
            assert expired.headers["X-Test-Probe"] == "timeout-inventory"
            assert expired.headers["X-Test-Maintenance"] == "unavailable"
            busy = await probe.readiness(request)
            assert busy.status_code == 503 and busy.headers["X-Test-Probe"] == "busy"
        finally:
            release.set()
            await asyncio.wrap_future(probe._WORKER.submit(lambda: None))
        check.assert_called_once()
        check.side_effect = RuntimeError("private")
        monkeypatch.setattr(probe, "_TIMEOUT", 2)
        failed = await probe.readiness(request)
        assert failed.status_code == 503 and failed.headers["X-Test-Probe"] == "failed-inventory"
        check.side_effect = None
        check.return_value = "ready"
        assert (await probe.readiness(request)).status_code == 204

    asyncio.run(exercise())


@pytest.mark.parametrize("pending,expected", [(False, ["no_local_blocker"]), (True, ["pending_job"])])
def test_maintenance_inventory_is_read_only_and_scoped(rows, monkeypatch, pending, expected):
    from hypermesh_service import managed_lab_fixture

    alias = "halo395-1"
    hardware = managed_lab_fixture.CLASSES[alias]
    host = rows["devices"]["host"]
    host.update(serial="managed-fleet:shared:" + alias, host_org_id=capacity.PRIMARY, lab=True,
                host_name=alias, class_id=hardware)
    monkeypatch.setenv("PLANE_TEST_MANAGED_LABS", json.dumps([alias]))
    monkeypatch.setattr(managed_lab_fixture, "aliases", lambda: [alias])
    session = MagicMock()
    session.scalar.side_effect = [None, uuid4() if pending else None]
    results = capacity.maintenance_inventory(session, rows["devices"])
    assert results == {hardware: expected}
    for call in session.scalar.call_args_list:
        query = call.args[0]
        assert query.is_select
        values = query.compile().params.values()
        assert host["id"] in values and TENANT in values
    store = capacity.HypermeshStore(capacity.Inventory(rows, set()))
    states = dict(STATES, maintenance=results)
    lines = capacity.report(store, states, fleet=True).splitlines()
    assert [s for s in lines if s.startswith("TEST maintenance ")] == [
        f"TEST maintenance {hardware} {expected[0]}"]
    assert "TEST maintenance " not in capacity.report(store, states)
    session.reset_mock()
    assert not capacity.maintenance_inventory(session, {"host": host | {"tenant_id": uuid4()}})
    assert not capacity.maintenance_inventory(session, {"host": host, "other": host | {"id": uuid4()}})
    session.scalar.assert_not_called()


@pytest.mark.parametrize("alias,kind", [
    ("halo395-1", "halo-build"), ("halo495-1", "halo-build"),
    ("macmini-1", "mac-build"),
    ("agx64-1", "jetson-build"), ("j4012-1", "jetson-build"),
])
def test_lab_build_requires_current_test_health(rows, alias, kind):
    from hypermesh_service.managed_lab_fixture import CLASSES

    now = datetime.now(UTC)
    hardware = CLASSES[alias]
    rows["devices"]["host"].update(host_name=alias, class_id=hardware, lab=True,
        serial="managed-fleet:shared:" + alias, host_org_id=capacity.PRIMARY, path_b_state="uncertified")

    def builds(**changes):
        original = rows["device_health"]["host"]
        rows["device_health"]["host"] = original | changes
        store = capacity.HypermeshStore(capacity.Inventory(rows, set()))
        devices = list(store.devices_for(TENANT).values())
        lines = list(capacity.lab_report(store, devices, [alias], now=now))
        posture = [line for line in lines if line.startswith("TEST lab-status ")]
        assert posture == ([] if changes else [
            f"TEST lab-status {hardware} uncertified selling clear unobserved"])
        rows["device_health"]["host"] = original
        return [line for line in lines if line.startswith(f"TEST {kind} ")]

    assert builds() == [f"TEST {kind} {hardware} 0.0.101 {'a' * 40} uncertified"]
    assert not builds(build_channel="prod")
    assert not builds(build_commit="unknown")
    assert not builds(build_version="0.0.100")
    assert not builds(received_at=now - timedelta(seconds=121))
    assert not builds(received_at=now + timedelta(seconds=1))

def test_automatic_status_requires_matching_environment_shape_and_revision():
    device = SimpleNamespace(id=uuid4(), observed_environment_hash="env", hardware_shape_signature="shape")
    revision = uuid4()
    store = MagicMock()
    store.catalog_for.return_value = {"model": SimpleNamespace(benchmark_revision=revision)}
    job = SimpleNamespace(device_id=device.id, environment_hash="env", catalog_id="model",
                          status=SimpleNamespace(value="passed"), created_at=datetime.now(UTC),
                          lab_binding=dict(automatic=True, fleet_plan_id="plan", hardware_shape_signature="shape",
                                           model_revision=str(revision)))
    store.jobs_for.return_value = {"job": job}
    assert capacity.latest_automatic_job(store, device) is job
    for key, value in (("automatic", False), ("hardware_shape_signature", "other"), ("model_revision", "old")):
        with pytest.MonkeyPatch.context() as patch:
            patch.setitem(job.lab_binding, key, value)
            assert capacity.latest_automatic_job(store, device) is None
    job.environment_hash = "old"
    assert capacity.latest_automatic_job(store, device) is None


@pytest.mark.parametrize("outcome,reason,expected", [
    ("failed", "unbenchable:metal_report_invalid", "metal_report_invalid"),
    ("failed", "unbenchable:runtime_exit_78", "runtime_exit"),
    ("failed", "unbenchable:scorecard-rejected", "scorecard_rejected"),
    ("failed", "unbenchable:private detail", "other"),
    ("failed", None, "other"),
    ("passed", "unbenchable:metal_report_invalid", None),
])
def test_lab_failure_is_bounded(rows, monkeypatch, outcome, reason, expected):
    rows["devices"]["host"].update(host_name="macmini-1", class_id="apple-silicon", lab=True,
        serial="managed-fleet:shared:macmini-1", host_org_id=capacity.PRIMARY, path_b_state="uncertified")
    store = capacity.HypermeshStore(capacity.Inventory(rows, set()))
    job = SimpleNamespace(status=SimpleNamespace(value=outcome), dispatch_skip_reason=reason,
                          created_at=datetime.now(UTC), catalog_id="absent")
    monkeypatch.setattr(capacity, "latest_automatic_job", lambda *_: job)
    lines = list(capacity.lab_report(store, list(store.devices_for(TENANT).values()),
                                     ["macmini-1"], now=datetime.now(UTC)))
    failures = [line for line in lines if line.startswith("TEST lab-failure ")]
    assert failures == ([f"TEST lab-failure apple-silicon {expected}"] if expected else [])


def test_fleet_card_requires_current_publication(monkeypatch):
    from hypermesh_service import benchmark_matrix

    now = datetime.now(UTC)
    store = MagicMock()
    device = SimpleNamespace(id=uuid4(), class_id="halo")
    job = SimpleNamespace(id=uuid4(), catalog_id="model", status=SimpleNamespace(value="passed"),
                          file_hash="hash", image_hash="hash", runtime="vulkan", suite_id="pack",
                          environment_hash="env", image_ref="ref",
                          certification_evidence=dict(sample_ms=60000, decode_tok_s=10,
                                                      measured_at=now.isoformat()))
    store.catalog_for.return_value = {"model": SimpleNamespace(file_hash="hash", runtime="vulkan",
                                                              image_ref="ref", class_id="halo")}
    cards = store.scorecards_for.return_value = {}
    assert capacity.fleet_scorecard(store, device, job) == "missing"
    cards["row"] = card = SimpleNamespace(device_id=device.id, catalog_id="model", class_id="halo",
        certification_job_id=job.id, environment_hash="env", runtime="vulkan", image_hash="hash",
        prompt_pack="pack", image_ref="ref", sustained=True, recorded_at=now, sample_ms=60000, decode_tok_s=10)
    monkeypatch.setattr(benchmark_matrix, "qualifies", lambda *_: False)
    assert capacity.fleet_scorecard(store, device, job) == "unknown"
    monkeypatch.setattr(benchmark_matrix, "qualifies", lambda *_: True)
    assert capacity.fleet_scorecard(store, device, job) == "accepted"
    for field in ("certification_job_id", "environment_hash", "image_hash"):
        with monkeypatch.context() as patch:
            patch.setattr(card, field, "old")
            assert capacity.fleet_scorecard(store, device, job) == "stale"
    job.status.value = "failed"
    job.dispatch_skip_reason = "unbenchable:scorecard-rejected"
    assert capacity.fleet_scorecard(store, device, job) == "rejected"
