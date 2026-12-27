"""Read-only startup inventory using real in-memory placement and certification."""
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


def observe(rows, reserved=()):
    store = capacity.HypermeshStore(capacity.Inventory(rows, set(reserved)))
    return capacity.report(store).splitlines()[0].split()[-1]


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
    store = capacity.snapshot(ENV)
    assert "default_transaction_read_only=on" in engine.call_args.kwargs["connect_args"]["options"]
    source.return_value.load_rows_snapshot.assert_called_once_with(capacity.TABLES, TENANT)
    source.return_value.reserved_lab_devices.assert_called_once_with(TENANT)
    session.return_value.__exit__.assert_called_once()
    engine.return_value.dispose.assert_called_once()
    assert isinstance(store._persist, capacity.Inventory)
    assert capacity.report(store).splitlines()[0].endswith(" candidate")
    assert len(source.return_value.method_calls) == 2


def test_output_is_fixed_and_bounded(rows, monkeypatch, capsys):
    monkeypatch.setattr(capacity, "snapshot", lambda _: capacity.HypermeshStore(capacity.Inventory(rows, set())))
    monkeypatch.setattr(capacity.sys, "stdin", SimpleNamespace(buffer=BytesIO(json.dumps(INPUT).encode())))
    capacity.main()
    captured = capsys.readouterr()
    expected = [f"TEST capacity {host} {catalog} missing" for host in INPUT["hosts"] for catalog in INPUT["catalogs"]]
    expected[0] = f"TEST capacity AGX64-1 {CATALOG} candidate"
    assert captured.out.splitlines() == expected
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
