"""Host enrollments must never be lost or reported as saved when they are not.

Covers the enrollment write failing hard, the startup guard that refuses to
serve from a database that looks wiped, and the SQL persist refusing to fall
back to process memory.
"""

from __future__ import annotations

import base64
import json
import secrets
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from conftest import tenant_session_headers
from hypermesh_service import enrollment_guard as guard
from hypermesh_service import machine_identity as mi
from hypermesh_service import persist as persist_mod
from hypermesh_service.deenroll import deenroll_device
from hypermesh_service.domain.models import Device


def test_missing_version_table_blocks():
    result = guard.evaluate(version_present=False, enrolled_hosts=3, high_water=3, allow_empty=False)
    assert result.blocked and "freshly initialized" in result.reason


def test_zero_hosts_after_marker_blocks():
    result = guard.evaluate(version_present=True, enrolled_hosts=0, high_water=2, allow_empty=False)
    assert result.blocked and "wiped" in result.reason


def test_bootstrap_flag_overrides_but_keeps_reason():
    result = guard.evaluate(version_present=False, enrolled_hosts=0, high_water=0, allow_empty=True)
    assert not result.blocked and result.reason


def test_healthy_database_passes():
    assert not guard.evaluate(version_present=True, enrolled_hosts=0, high_water=0, allow_empty=False).blocked
    assert not guard.evaluate(version_present=True, enrolled_hosts=4, high_water=5, allow_empty=False).blocked


def test_marker_only_rises(tmp_path):
    path = tmp_path / "guard" / "marker.json"
    assert guard.read_high_water(path) == 0
    assert guard.record_high_water(path, 3) == 3
    assert guard.record_high_water(path, 1) == 3
    assert json.loads(path.read_text()) == {"max_enrolled_hosts": 3}


def test_unreadable_marker_is_an_error(tmp_path):
    path = tmp_path / "marker.json"
    path.write_text("not json")
    with pytest.raises(RuntimeError, match="unreadable"):
        guard.read_high_water(path)


class _FakeSql:
    session_factory = object()

    def __init__(self, tenants):
        self._tenants = tenants

    def known_tenant_ids(self):
        return self._tenants


def _store(devices_by_tenant):
    return SimpleNamespace(devices_for=lambda tid: devices_by_tenant.get(tid, {}))


def test_startup_blocks_wiped_database_and_sets_metric(tmp_path, monkeypatch):
    marker = tmp_path / "marker.json"
    marker.write_text(json.dumps({"max_enrolled_hosts": 1}))
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))
    monkeypatch.delenv(guard.ALLOW_EMPTY_ENV, raising=False)
    monkeypatch.setattr(guard, "sql_version_present", lambda factory: True)
    result = guard.check_at_startup(_FakeSql([uuid.uuid4()]), _store({}))
    assert result.blocked
    assert guard.GUARD_BLOCKED._value.get() == 1


def test_startup_records_high_water_when_healthy(tmp_path, monkeypatch):
    marker = tmp_path / "marker.json"
    tenant = uuid.uuid4()
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))
    monkeypatch.setattr(guard, "sql_version_present", lambda factory: True)
    hosts = {i: SimpleNamespace(enrolled=True, archived_at=None) for i in range(2)}
    hosts["archived"] = SimpleNamespace(enrolled=True, archived_at="x")
    result = guard.check_at_startup(_FakeSql([tenant]), _store({tenant: hosts}))
    assert not result.blocked and result.enrolled_hosts == 2
    assert guard.read_high_water(marker) == 2
    assert guard.GUARD_BLOCKED._value.get() == 0


def test_memory_persist_is_never_blocked():
    assert not guard.check_at_startup(persist_mod.MemoryPersistSession(), _store({})).blocked


def test_sql_init_failure_does_not_fall_back_to_memory(monkeypatch):
    def boom(url):
        raise RuntimeError("database unreachable")

    monkeypatch.setattr(persist_mod.SqlPersistSession, "from_url", classmethod(lambda cls, url: boom(url)))
    with pytest.raises(RuntimeError, match="unreachable"):
        persist_mod.resolve_persist(True, "postgresql+asyncpg://u:p@db:5432/controlplane")


@pytest.mark.asyncio
async def test_blocked_guard_answers_503_but_health_stays_up(app, http_client):
    app.state.database_guard = guard.GuardResult(True, "test", 0, 1)
    blocked = await http_client.get("/api/v1/hypermesh/devices")
    assert blocked.status_code == 503
    assert blocked.headers["retry-after"] == "60"
    health = await http_client.get("/health")
    assert health.status_code != 503


@pytest.fixture
def owner(host_grants, tenant_a, monkeypatch):
    async def relay(tenant_id, operation, payload, **kwargs):
        return {"revoked": True, "connections_disabled": 0}

    monkeypatch.setattr(mi, "authority", relay)
    sub, org = str(uuid.uuid4()), uuid.uuid4()
    host_grants[sub] = org
    return org, tenant_session_headers(tenant_a, sub=sub, extra_roles=["host"])


@pytest.mark.asyncio
async def test_enrollment_write_failure_returns_error_and_no_credential(app, http_client, owner, tenant_a, monkeypatch):
    org, headers = owner
    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=headers,
        json={
            "class_id": "nx-volume",
            "host_org_id": str(org),
            "serial": "DUR-" + secrets.token_hex(4),
            "path_a": {
                "sku": "Super J4012",
                "vendor": "Seeed",
                "module": "Orin NX 16GB",
                "intake_result": "accepted",
                "identity": "dur-" + secrets.token_hex(4),
            },
        },
    )
    assert created.status_code == 201, created.text
    device_id = uuid.UUID(created.json()["id"])
    persist = app.state.hm_persist
    real_upsert = persist.upsert

    def failing_upsert(table, tenant_id, key, payload):
        if table == "devices" and payload.get("enrolled"):
            raise RuntimeError("commit failed")
        return real_upsert(table, tenant_id, key, payload)

    monkeypatch.setattr(persist, "upsert", failing_upsert)
    response = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers={"X-Tenant-ID": headers["X-Tenant-ID"]},
        json={
            "enroll_token": created.json()["issued_enroll_token"],
            "host_name": "dur-" + secrets.token_hex(3),
            "wg_public_key": base64.b64encode(secrets.token_bytes(32)).decode(),
        },
    )
    assert response.status_code == 503, response.text
    assert "device_secret" not in response.text
    stored = app.state.hm_store.devices_for(tenant_a)[device_id]
    assert stored.enrolled is False
    # The token was not consumed, so the host can retry.
    monkeypatch.setattr(persist, "upsert", real_upsert)
    retry = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers={"X-Tenant-ID": headers["X-Tenant-ID"]},
        json={
            "enroll_token": created.json()["issued_enroll_token"],
            "host_name": "dur-" + secrets.token_hex(3),
            "wg_public_key": base64.b64encode(secrets.token_bytes(32)).decode(),
        },
    )
    assert retry.status_code == 200, retry.text


def test_marker_lowers_only_on_deliberate_deenrollment(tmp_path, monkeypatch):
    path = tmp_path / "marker.json"
    monkeypatch.setenv(guard.MARKER_ENV, str(path))
    tenant = uuid.uuid4()
    host = SimpleNamespace(enrolled=True, archived_at=None)
    devices = {1: host}
    store = _store({tenant: devices})
    guard.note_enrollment(store, tenant)
    assert guard.read_high_water(path) == 1
    devices.clear()
    guard.note_enrollment(store, tenant)
    assert guard.read_high_water(path) == 1
    guard.note_deenrollment(store, tenant)
    assert guard.read_high_water(path) == 0


def test_unwritable_marker_blocks_startup(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setenv(guard.MARKER_ENV, str(blocker / "marker.json"))
    monkeypatch.delenv(guard.ALLOW_EMPTY_ENV, raising=False)
    monkeypatch.setattr(guard, "sql_version_present", lambda factory: True)
    tenant = uuid.uuid4()
    hosts = {1: SimpleNamespace(enrolled=True, archived_at=None)}
    result = guard.check_at_startup(_FakeSql([tenant]), _store({tenant: hosts}))
    assert result.blocked and "not writable" in result.reason


class _Session:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def connection(self):
        return self


def test_legacy_version_table_does_not_provision_an_owner(monkeypatch):
    import sqlalchemy

    tables = {"alembic_version": 1}

    class _Inspector:
        def has_table(self, name, schema=None):
            return name in tables

    class _Result:
        def __init__(self, n):
            self.n = n

        def scalar_one(self):
            return self.n

    session = _Session()
    session.execute = lambda stmt: _Result("public")
    monkeypatch.setattr(sqlalchemy, "inspect", lambda conn: _Inspector())
    assert not guard.sql_version_present(lambda: session)
    tables.clear()
    assert not guard.sql_version_present(lambda: session)


@pytest.mark.asyncio
async def test_guard_503_keeps_revision_header(app, http_client):
    app.state.database_guard = guard.GuardResult(True, "test", 0, 1)
    blocked = await http_client.get("/api/v1/hypermesh/devices")
    assert blocked.status_code == 503
    ok = await http_client.get("/health")
    revision_headers = {k for k in ok.headers if "revision" in k.lower()}
    assert revision_headers <= set(blocked.headers)


def test_missing_marker_is_written_even_with_zero_hosts(tmp_path, monkeypatch):
    marker = tmp_path / "guard" / "marker.json"
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))
    monkeypatch.setattr(guard, "sql_version_present", lambda factory: True)
    result = guard.check_at_startup(_FakeSql([uuid.uuid4()]), _store({}))
    assert not result.blocked
    assert json.loads(marker.read_text()) == {"max_enrolled_hosts": 0}


def test_marker_count_is_taken_under_the_lock(tmp_path):
    path = tmp_path / "marker.json"
    seen = []

    def count():
        seen.append((path.parent / "marker.json.lock").exists())
        return 2

    assert guard.record_high_water(path, count) == 2
    assert seen == [True]


def test_bootstrap_resets_stale_marker_to_current_count(tmp_path, monkeypatch):
    marker = tmp_path / "marker.json"
    marker.write_text(json.dumps({"max_enrolled_hosts": 4}))
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))
    monkeypatch.setenv(guard.ALLOW_EMPTY_ENV, "1")
    monkeypatch.setattr(guard, "sql_version_present", lambda factory: True)
    result = guard.check_at_startup(_FakeSql([uuid.uuid4()]), _store({}))
    assert not result.blocked
    assert result.high_water == 0
    assert guard.read_high_water(marker) == 0
    monkeypatch.delenv(guard.ALLOW_EMPTY_ENV, raising=False)
    again = guard.check_at_startup(_FakeSql([uuid.uuid4()]), _store({}))
    assert not again.blocked
    assert guard.read_high_water(marker) == 0


def test_bootstrap_replaces_unreadable_marker(tmp_path, monkeypatch):
    marker = tmp_path / "marker.json"
    marker.write_text("not json")
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))
    monkeypatch.setenv(guard.ALLOW_EMPTY_ENV, "1")
    monkeypatch.setattr(guard, "sql_version_present", lambda factory: True)
    tenant = uuid.uuid4()
    hosts = {1: SimpleNamespace(enrolled=True, archived_at=None)}
    result = guard.check_at_startup(_FakeSql([tenant]), _store({tenant: hosts}))
    assert not result.blocked
    assert json.loads(marker.read_text()) == {"max_enrolled_hosts": 1}
    monkeypatch.delenv(guard.ALLOW_EMPTY_ENV, raising=False)
    again = guard.check_at_startup(_FakeSql([tenant]), _store({tenant: hosts}))
    assert not again.blocked
    assert guard.read_high_water(marker) == 1


def test_blocked_startup_exports_stored_high_water(tmp_path, monkeypatch):
    marker = tmp_path / "marker.json"
    marker.write_text(json.dumps({"max_enrolled_hosts": 2}))
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))
    monkeypatch.delenv(guard.ALLOW_EMPTY_ENV, raising=False)
    monkeypatch.setattr(guard, "sql_version_present", lambda factory: True)
    guard.ENROLLED_HOSTS_HIGH_WATER.set(0)
    result = guard.check_at_startup(_FakeSql([uuid.uuid4()]), _store({}))
    assert result.blocked and result.high_water == 2
    assert guard.ENROLLED_HOSTS_HIGH_WATER._value.get() == 2
    assert guard.read_high_water(marker) == 2


def test_known_count_does_not_lower_marker_or_load_devices(tmp_path, monkeypatch):
    marker = tmp_path / "marker.json"
    marker.write_text(json.dumps({"max_enrolled_hosts": 9}))
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))

    def scanned(*args, **kwargs):
        raise AssertionError("enrolled hosts were scanned")

    monkeypatch.setattr(guard, "count_enrolled", scanned)
    guard.note_known_count(4)
    assert guard.read_high_water(marker) == 9
    monkeypatch.delenv(guard.MARKER_ENV, raising=False)
    guard.note_known_count(4)


@pytest.mark.asyncio
async def test_completed_registration_retry_does_not_overwrite_marker(monkeypatch, tmp_path):
    """A completed retry must not write a count taken before the marker lock.

    A concurrent de-enrollment can lower the marker after that count. Writing
    the stale number would block the next start of an intact database that
    legitimately has zero hosts.
    """

    from starlette.requests import Request
    from starlette.responses import Response

    from hypermesh_service import host_registration as hr

    marker = tmp_path / "marker.json"
    marker.write_text(json.dumps({"max_enrolled_hosts": 0}))
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))

    async def already_completed(request, request_id):
        return {"state": "completed"}, None, False

    def refused(*args, **kwargs):
        raise AssertionError("completed retry updated the marker")

    monkeypatch.setattr(hr, "complete_once", already_completed)
    monkeypatch.setattr(guard, "count_enrolled", refused)
    monkeypatch.setattr(guard, "note_enrollment", refused)
    monkeypatch.setattr(guard, "note_known_count", refused)
    monkeypatch.setattr(guard, "record_high_water", refused)
    request = Request({"type": "http", "headers": []})
    result = await hr.complete_registration(request, uuid.uuid4(), Response())
    assert result == {"state": "completed"}
    assert guard.read_high_water(marker) == 0
    marker.write_text(json.dumps({"max_enrolled_hosts": 9}))
    await hr.complete_registration(request, uuid.uuid4(), Response())
    assert guard.read_high_water(marker) == 9


@pytest.mark.asyncio
async def test_new_registration_still_counts_from_the_store(monkeypatch):
    from starlette.requests import Request
    from starlette.responses import Response

    from hypermesh_service import host_registration as hr
    from hypermesh_service.interfaces.api import routes

    async def created(request, request_id):
        return {"state": "completed"}, None, True

    seen = []
    monkeypatch.setattr(hr, "complete_once", created)
    monkeypatch.setattr(guard, "note_enrollment", lambda store, tenant_id=None: seen.append(store))
    monkeypatch.setattr(routes, "_store", lambda request: "store")
    request = Request({"type": "http", "headers": []})
    result = await hr.complete_registration(request, uuid.uuid4(), Response())
    assert result == {"state": "completed"}
    assert seen == ["store"]


def _retired_device(**updates) -> Device:
    body = {
        "id": uuid.uuid4(),
        "tenant_id": uuid.uuid4(),
        "class_id": "nx-volume",
        "host_org_id": uuid.uuid4(),
        "serial": "retry",
        "path_a": {"sku": "sku", "vendor": "vendor", "module": "module", "identity": "id"},
        "created_at": datetime.now(UTC),
        "enrolled": True,
        "device_secret_hash": "hash",
    }
    body.update(updates)
    return Device(**body)


@pytest.mark.asyncio
async def test_deenroll_retry_skips_marker_sync(monkeypatch):
    device = _retired_device()
    bucket = {device.id: device}
    store = SimpleNamespace(
        devices_for=lambda tenant_id: bucket,
        active_lease_on_device=lambda tenant_id, device_id: None,
    )
    calls = []

    async def revoked(*args, **kwargs):
        return None

    class _Publisher:
        async def publish(self, **kwargs):
            return None

    def scanned(*args, **kwargs):
        raise AssertionError("enrolled hosts were scanned")

    monkeypatch.setattr("hypermesh_service.machine_identity.revoke_retired_host", revoked)
    monkeypatch.setattr("hypermesh_service.deenroll.revoke_tunnels_for_device", lambda *args, **kwargs: None)
    monkeypatch.setattr(guard, "note_deenrollment", lambda store, tenant_id=None: calls.append(tenant_id))
    monkeypatch.setattr(guard, "count_enrolled", scanned)

    retired = await deenroll_device(store, device.tenant_id, device.id)
    assert retired.enrolled is False
    assert calls == [device.tenant_id]
    again = await deenroll_device(store, device.tenant_id, device.id)
    assert again.enrolled is False
    assert calls == [device.tenant_id]


class _CountSessions:
    def __init__(self, *, sees_all: bool, counts: dict):
        self.sees_all = sees_all
        self.counts = counts
        self.sql = []
        self.counts_taken = []
        self.current_tenant = None

    def __call__(self):
        return self

    def __enter__(self):
        self.current_tenant = None
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, statement, params=None):
        sql = str(statement)
        self.sql.append(sql)
        if "set_config" in sql:
            self.current_tenant = uuid.UUID(str(params["tid"]))
        sees_all = self.sees_all

        class _Result:
            def scalar_one(_self):
                return sees_all

        return _Result()

    def scalar(self, statement):
        self.counts_taken.append((self.current_tenant, statement))
        if self.sees_all:
            return self.counts[None]
        return self.counts[self.current_tenant]


def _assert_count_sql(statement, tenant=None):
    compiled = statement.compile()
    sql = str(compiled).lower()
    assert "count(" in sql
    assert "hypermesh_devices" in sql
    assert "enrolled" in sql
    assert "archived_at" in sql
    if tenant is None:
        assert "tenant_id" not in sql
    else:
        assert tenant in compiled.params.values()


def test_deenrollment_aggregate_does_not_load_devices(tmp_path, monkeypatch):
    marker = tmp_path / "marker.json"
    marker.write_text(json.dumps({"max_enrolled_hosts": 5}))
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))
    tenant = uuid.uuid4()
    other = uuid.uuid4()
    sessions = _CountSessions(sees_all=False, counts={tenant: 0, other: 2})
    listed = []

    def known_tenant_ids():
        listed.append(True)
        return [tenant, other]

    def loaded(*args, **kwargs):
        raise AssertionError("enrolled hosts were loaded")

    store = SimpleNamespace(
        _persist=SimpleNamespace(session_factory=sessions, known_tenant_ids=known_tenant_ids),
        devices_for=loaded,
    )
    monkeypatch.setattr(guard, "count_enrolled", loaded)
    original = guard._sql_enrolled_aggregate

    def counted(session_factory, persist, tenant_id):
        assert (marker.parent / (marker.name + ".lock")).exists()
        return original(session_factory, persist, tenant_id)

    monkeypatch.setattr(guard, "_sql_enrolled_aggregate", counted)
    guard.note_deenrollment(store, tenant)
    assert guard.read_high_water(marker) == 2
    assert listed == [True]
    assert len(sessions.counts_taken) == 2
    for taken_tenant, statement in sessions.counts_taken:
        _assert_count_sql(statement, tenant=taken_tenant)
    assert {taken_tenant for taken_tenant, _statement in sessions.counts_taken} == {tenant, other}


def test_deenrollment_aggregate_is_one_query_when_role_sees_all_tenants(tmp_path, monkeypatch):
    marker = tmp_path / "marker.json"
    marker.write_text(json.dumps({"max_enrolled_hosts": 5}))
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))
    sessions = _CountSessions(sees_all=True, counts={None: 2})

    def known_tenant_ids():
        raise AssertionError("tenants were listed")

    def loaded(*args, **kwargs):
        raise AssertionError("enrolled hosts were loaded")

    store = SimpleNamespace(
        _persist=SimpleNamespace(session_factory=sessions, known_tenant_ids=known_tenant_ids),
        devices_for=loaded,
    )
    monkeypatch.setattr(guard, "count_enrolled", loaded)
    guard.note_deenrollment(store, uuid.uuid4())
    assert guard.read_high_water(marker) == 2
    assert len(sessions.counts_taken) == 1
    _assert_count_sql(sessions.counts_taken[0][1])
    assert not any("set_config" in sql for sql in sessions.sql)


def test_deenrollment_without_marker_does_not_count(monkeypatch):
    monkeypatch.delenv(guard.MARKER_ENV, raising=False)

    def counted():
        raise AssertionError("counted without a marker")

    store = SimpleNamespace(
        _persist=SimpleNamespace(session_factory=counted, known_tenant_ids=counted),
        devices_for=counted,
    )
    guard.note_deenrollment(store, uuid.uuid4())


# Failed marker lowering on de-enrollment must stay repairable.


def _deenroll_store(device):
    bucket = {device.id: device}
    return SimpleNamespace(
        devices_for=lambda tenant_id: bucket,
        active_lease_on_device=lambda tenant_id, device_id: None,
    )


def _quiet_deenroll(monkeypatch):
    async def revoked(*args, **kwargs):
        return None

    class _Publisher:
        async def publish(self, **kwargs):
            return None

    monkeypatch.setattr("hypermesh_service.machine_identity.revoke_retired_host", revoked)
    monkeypatch.setattr("hypermesh_service.deenroll.revoke_tunnels_for_device", lambda *args, **kwargs: None)


@pytest.mark.asyncio
async def test_failed_marker_lowering_fails_deenrollment_and_retry_repairs(tmp_path, monkeypatch):
    from fastapi import HTTPException

    device = _retired_device()
    store = _deenroll_store(device)
    _quiet_deenroll(monkeypatch)
    marker = tmp_path / "marker.json"
    marker.write_text(json.dumps({"max_enrolled_hosts": 1}))
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))
    original = guard._write_marker

    def full_disk(path, value):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(guard, "_write_marker", full_disk)
    with pytest.raises(HTTPException) as excinfo:
        await deenroll_device(store, device.tenant_id, device.id)
    assert excinfo.value.status_code == 503
    assert store.devices_for(device.tenant_id)[device.id].enrolled is False
    assert guard.read_high_water(marker) == 1

    monkeypatch.setattr(guard, "_write_marker", original)
    again = await deenroll_device(store, device.tenant_id, device.id)
    assert again.enrolled is False
    assert guard.read_high_water(marker) == 0


@pytest.mark.asyncio
async def test_retired_retry_with_zero_marker_does_not_count(tmp_path, monkeypatch):
    device = _retired_device(enrolled=False, device_secret_hash=None)
    store = _deenroll_store(device)
    _quiet_deenroll(monkeypatch)
    marker = tmp_path / "marker.json"
    marker.write_text(json.dumps({"max_enrolled_hosts": 0}))
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))

    def counted(*args, **kwargs):
        raise AssertionError("retry counted hosts")

    monkeypatch.setattr(guard, "_enrolled_aggregate", counted)
    await deenroll_device(store, device.tenant_id, device.id)


def test_retired_retry_does_not_lower_marker_below_real_count(tmp_path, monkeypatch):
    marker = tmp_path / "marker.json"
    marker.write_text(json.dumps({"max_enrolled_hosts": 3}))
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))
    monkeypatch.setattr(guard, "_enrolled_aggregate", lambda store, tenant_id: 3)
    guard.repair_after_deenrollment(SimpleNamespace(), uuid.uuid4())
    assert guard.read_high_water(marker) == 3


# Startup evaluation is a consistent snapshot and a blocked guard re-checks.


def test_startup_count_and_marker_read_share_the_lock(tmp_path, monkeypatch):
    marker = tmp_path / "marker.json"
    marker.write_text(json.dumps({"max_enrolled_hosts": 1}))
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))
    monkeypatch.delenv(guard.ALLOW_EMPTY_ENV, raising=False)
    monkeypatch.setattr(guard, "sql_version_present", lambda factory: True)
    held = []
    original_count = guard.count_enrolled
    original_read = guard.read_high_water

    def counted(store, tenant_ids):
        held.append(("count", _lock_held(marker)))
        return original_count(store, tenant_ids)

    def read(path):
        held.append(("read", _lock_held(marker)))
        return original_read(path)

    monkeypatch.setattr(guard, "count_enrolled", counted)
    monkeypatch.setattr(guard, "read_high_water", read)
    tenant = uuid.uuid4()
    hosts = {1: SimpleNamespace(enrolled=True, archived_at=None)}
    assert not guard.check_at_startup(_FakeSql([tenant]), _store({tenant: hosts})).blocked
    assert held and all(locked for _name, locked in held)


def _lock_held(marker) -> bool:
    import fcntl

    with open(marker.parent / (marker.name + ".lock"), "a") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return False


@pytest.mark.asyncio
async def test_blocked_guard_unblocks_after_marker_is_lowered(tmp_path, monkeypatch):
    import asyncio

    marker = tmp_path / "marker.json"
    marker.write_text(json.dumps({"max_enrolled_hosts": 1}))
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))
    monkeypatch.delenv(guard.ALLOW_EMPTY_ENV, raising=False)
    monkeypatch.setattr(guard, "sql_version_present", lambda factory: True)
    persist, store = _FakeSql([uuid.uuid4()]), _store({})
    state = SimpleNamespace(database_guard=guard.check_at_startup(persist, store))
    assert state.database_guard.blocked
    # The racing de-enrollment finishes lowering the marker.
    guard.record_high_water(marker, 0, allow_lower=True)
    monkeypatch.setattr(guard, "_sql_enrolled_aggregate",
                        lambda *_: guard.count_enrolled(store, persist.known_tenant_ids()))
    stop = asyncio.Event()
    task = asyncio.create_task(
        guard.recheck_periodically(state, persist, store, stop, interval_s=0.01)
    )

    async def recovered():
        while state.database_guard.blocked:
            await asyncio.sleep(0.001)

    try:
        await asyncio.wait_for(recovered(), timeout=5)
        assert not task.done()  # Recovery must not disable subsequent checks.
    finally:
        stop.set()
        await asyncio.wait_for(task, timeout=5)
    assert not state.database_guard.blocked
    assert guard.GUARD_BLOCKED._value.get() == 0


@pytest.mark.asyncio
async def test_wiped_database_stays_blocked_on_recheck(tmp_path, monkeypatch):
    import asyncio

    marker = tmp_path / "marker.json"
    marker.write_text(json.dumps({"max_enrolled_hosts": 2}))
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))
    monkeypatch.delenv(guard.ALLOW_EMPTY_ENV, raising=False)
    monkeypatch.setattr(guard, "sql_version_present", lambda factory: True)
    persist, store = _FakeSql([uuid.uuid4()]), _store({})
    state = SimpleNamespace(database_guard=guard.check_at_startup(persist, store))
    monkeypatch.setattr(guard, "_sql_enrolled_aggregate",
                        lambda *_: guard.count_enrolled(store, persist.known_tenant_ids()))
    stop = asyncio.Event()
    task = asyncio.create_task(
        guard.recheck_periodically(state, persist, store, stop, interval_s=0.01)
    )
    await asyncio.sleep(0.1)
    assert state.database_guard.blocked
    assert guard.read_high_water(marker) == 2
    stop.set()
    await asyncio.wait_for(task, timeout=5)


# Enrollment uses the bounded aggregate, never a fleet scan.


def test_enrollment_uses_aggregate_and_does_not_load_devices(tmp_path, monkeypatch):
    marker = tmp_path / "marker.json"
    marker.write_text(json.dumps({"max_enrolled_hosts": 1}))
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))
    sessions = _CountSessions(sees_all=True, counts={None: 3})

    def loaded(*args, **kwargs):
        raise AssertionError("enrolled hosts were loaded")

    store = SimpleNamespace(
        _persist=SimpleNamespace(session_factory=sessions, known_tenant_ids=loaded),
        devices_for=loaded,
    )
    monkeypatch.setattr(guard, "count_enrolled", loaded)
    guard.note_enrollment(store, uuid.uuid4())
    assert guard.read_high_water(marker) == 3
    assert len(sessions.counts_taken) == 1
    _assert_count_sql(sessions.counts_taken[0][1])


def test_enrollment_without_marker_does_not_count(monkeypatch):
    monkeypatch.delenv(guard.MARKER_ENV, raising=False)

    def counted(*args, **kwargs):
        raise AssertionError("counted without a marker")

    store = SimpleNamespace(
        _persist=SimpleNamespace(session_factory=counted, known_tenant_ids=counted),
        devices_for=counted,
    )
    guard.note_enrollment(store, uuid.uuid4())


def test_enrollment_writes_marker_only_when_count_rises(tmp_path, monkeypatch):
    marker = tmp_path / "marker.json"
    marker.write_text(json.dumps({"max_enrolled_hosts": 5}))
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))
    monkeypatch.setattr(guard, "_enrolled_aggregate", lambda store, tenant_id: 2)
    writes = []
    monkeypatch.setattr(guard, "_write_marker", lambda path, value: writes.append(value))
    guard.note_enrollment(SimpleNamespace(), uuid.uuid4())
    monkeypatch.setattr(guard, "_enrolled_aggregate", lambda store, tenant_id: 5)
    guard.note_enrollment(SimpleNamespace(), uuid.uuid4())
    assert writes == []
    monkeypatch.setattr(guard, "_enrolled_aggregate", lambda store, tenant_id: 6)
    guard.note_enrollment(SimpleNamespace(), uuid.uuid4())
    assert writes == [6]


def test_retired_retry_replaces_unreadable_marker(tmp_path, monkeypatch):
    marker = tmp_path / "marker.json"
    marker.write_text("not json")
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))
    monkeypatch.setattr(guard, "_enrolled_aggregate", lambda store, tenant_id: 1)
    guard.repair_after_deenrollment(SimpleNamespace(), uuid.uuid4())
    assert guard.read_high_water(marker) == 1


def test_retired_retry_reports_failure_while_marker_cannot_be_repaired(tmp_path, monkeypatch):
    marker = tmp_path / "marker.json"
    marker.write_text("not json")
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))
    monkeypatch.setattr(guard, "_enrolled_aggregate", lambda store, tenant_id: 0)

    def full_disk(path, value):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(guard, "_write_marker", full_disk)
    with pytest.raises(guard.MarkerUpdateFailed):
        guard.repair_after_deenrollment(SimpleNamespace(), uuid.uuid4())


def test_failed_marker_write_removes_temporary_file(tmp_path, monkeypatch):
    marker = tmp_path / "marker.json"

    def failed_replace(src, dst):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(guard.os, "replace", failed_replace)
    with pytest.raises(OSError):
        guard._write_marker(marker, 3)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("deliberate", [False, True])
async def test_healthy_replica_rechecks_after_host_count_drops(tmp_path, monkeypatch, deliberate):
    import asyncio

    marker = tmp_path / "marker.json"
    tenant = uuid.uuid4()
    hosts = {"host": SimpleNamespace(enrolled=True, archived_at=None)}
    persist, store = _FakeSql([tenant]), _store({tenant: hosts})
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))
    monkeypatch.delenv(guard.ALLOW_EMPTY_ENV, raising=False)
    monkeypatch.setattr(guard, "sql_version_present", lambda factory: True)
    state = SimpleNamespace(database_guard=guard.check_at_startup(persist, store))
    assert not state.database_guard.blocked
    assert guard.read_high_water(marker) == 1
    hosts.clear()
    if deliberate:
        guard.record_high_water(marker, 0, allow_lower=True)
    monkeypatch.setattr(guard, "_sql_enrolled_aggregate",
                        lambda *_: guard.count_enrolled(store, persist.known_tenant_ids()))
    stop = asyncio.Event()
    checked = asyncio.Event()
    loop = asyncio.get_running_loop()
    original = guard.check_at_startup

    def check(*args, **kwargs):
        result = original(*args, **kwargs)
        loop.call_soon_threadsafe(checked.set)
        return result

    monkeypatch.setattr(guard, "check_at_startup", check)
    task = asyncio.create_task(
        guard.recheck_periodically(state, persist, store, stop, interval_s=0.01)
    )
    try:
        await asyncio.wait_for(checked.wait(), timeout=5)
        # Shutdown waits for the in-flight snapshot to be assigned.
    finally:
        stop.set()
        await asyncio.wait_for(task, timeout=5)
    assert state.database_guard.blocked is not deliberate
    assert guard.read_high_water(marker) == (0 if deliberate else 1)


def test_isolated_snapshot_counts_without_touching_live_cache(tmp_path, monkeypatch):
    marker = tmp_path / "marker.json"
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))
    monkeypatch.delenv(guard.ALLOW_EMPTY_ENV, raising=False)
    monkeypatch.setattr(guard, "sql_version_present", lambda _: True)
    sessions = _CountSessions(sees_all=True, counts={None: 2})
    persist = SimpleNamespace(session_factory=sessions, known_tenant_ids=lambda: [])
    def forbidden(*_):
        raise AssertionError("snapshot mutated the live device cache")
    store = SimpleNamespace(devices_for=forbidden)
    result = guard.check_at_startup(persist, store, isolated=True)
    assert not result.blocked and result.enrolled_hosts == 2
    _assert_count_sql(sessions.counts_taken[0][1])


@pytest.mark.asyncio
async def test_blocked_marker_repair_requires_owner_and_retired_host(
    app, http_client, owner, tenant_a, tmp_path, monkeypatch,
):
    org, headers = owner
    marker = tmp_path / "marker.json"
    marker.write_text(json.dumps({"max_enrolled_hosts": 1}))
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))
    device = _retired_device(tenant_id=tenant_a, host_org_id=org,
                             enrolled=False, device_secret_hash=None,
                             archived_at=datetime.now(UTC))
    store = app.state.hm_store
    store.devices_for(tenant_a)[device.id] = device
    app.state.database_guard = guard.GuardResult(True, "database looks wiped", 0, 1)
    url = f"/api/v1/hypermesh/devices/{device.id}/deenroll"
    counted = []
    monkeypatch.setattr(guard, "_enrolled_aggregate", lambda *_: counted.append(True) or 0)
    denied = await http_client.post(url, headers={"X-Tenant-ID": str(tenant_a)})
    assert denied.status_code in (401, 403)
    wrong_org = tenant_session_headers(tenant_a, sub=str(uuid.uuid4()), extra_roles=["host"])
    assert (await http_client.post(url, headers=wrong_org)).status_code == 403
    assert not counted
    assert (await http_client.get("/api/v1/hypermesh/devices", headers=headers)).status_code == 503
    live = device.model_copy(update={"enrolled": True, "archived_at": None})
    store.devices_for(tenant_a)[device.id] = live
    assert (await http_client.post(url, headers=headers)).status_code == 503
    assert not counted
    store.devices_for(tenant_a)[device.id] = device
    original_write = guard._write_marker
    def disk_full(*_):
        raise OSError("marker unavailable")
    monkeypatch.setattr(guard, "_write_marker", disk_full)
    assert (await http_client.post(url, headers=headers)).status_code == 503
    assert guard.read_high_water(marker) == 1
    monkeypatch.setattr(guard, "_write_marker", original_write)
    response = await http_client.post(url, headers=headers)
    assert response.status_code == 200, response.text
    assert guard.read_high_water(marker) == 0
    assert counted == [True, True]
    # The repair does not itself unblock traffic; the next locked snapshot must pass.
    assert app.state.database_guard.blocked
    missing = f"/api/v1/hypermesh/devices/{uuid.uuid4()}/deenroll"
    assert (await http_client.post(missing, headers=headers)).status_code == 404


@pytest.mark.asyncio
async def test_blocked_retirement_retries_partial_revocation_before_marker_repair(
    app, http_client, owner, tenant_a, tmp_path, monkeypatch,
):
    org, headers = owner
    marker = tmp_path / "marker.json"
    marker.write_text(json.dumps({"max_enrolled_hosts": 1}))
    monkeypatch.setenv(guard.MARKER_ENV, str(marker))
    device = _retired_device(tenant_id=tenant_a, host_org_id=org,
                             enrolled=False, device_secret_hash=None,
                             archived_at=datetime.now(UTC))
    app.state.hm_store.devices_for(tenant_a)[device.id] = device
    app.state.database_guard = guard.GuardResult(True, "database looks wiped", 0, 1)
    calls = []
    failing = True

    async def revoke(tenant_id, device_id):
        calls.append((tenant_id, device_id))
        assert guard.read_high_water(marker) == 1
        if failing:
            raise mi.RevocationPending(partial=True)

    monkeypatch.setattr(mi, "revoke_retired_host", revoke)
    monkeypatch.setattr(guard, "_enrolled_aggregate", lambda *_: 0)
    url = f"/api/v1/hypermesh/devices/{device.id}/deenroll"
    pending = await http_client.post(url, headers=headers)
    assert pending.status_code == 503
    assert "credentials" in pending.json()["detail"]
    assert guard.read_high_water(marker) == 1
    assert app.state.database_guard.blocked
    failing = False
    recovered = await http_client.post(url, headers=headers)
    assert recovered.status_code == 200, recovered.text
    assert calls == [(tenant_a, device.id)] * 2
    assert guard.read_high_water(marker) == 0
    assert app.state.database_guard.blocked  # Still waits for the next snapshot.
