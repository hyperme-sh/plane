"""Enrollment discovery and retirement use durable identity, not inventory."""
import base64
import uuid
from datetime import UTC, datetime

import pytest

from hypermesh_service.host_discovery import enrolled_host, HostDiscoveryError
from hypermesh_service.deenroll import deenroll_device
from hypermesh_service.domain.models import Device, PathAAttest
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.seed import MARKETPLACE_TENANT_ID
from hypermesh_service.store import HypermeshStore, new_seeded_store


def test_discovery_ignores_retired_names_and_refuses_ambiguity():
    rows = [{"id": "old", "host_name": "box", "enrolled": True, "archived_at": "retired"},
            {"id": "new", "host_name": "box", "enrolled": True}]
    assert enrolled_host(rows, "box")["id"] == "new"
    with pytest.raises(HostDiscoveryError, match="no host named"):
        enrolled_host(rows, "missing")
    with pytest.raises(HostDiscoveryError, match="multiple hosts"):
        enrolled_host(rows + [dict(rows[1], id="another")], "box")


@pytest.mark.production_seed
@pytest.mark.asyncio
async def test_retirement_persists_and_allows_a_fresh_serial():
    persist = MemoryPersistSession()
    store = new_seeded_store(persist)
    device = Device(
        id=uuid.uuid4(), tenant_id=MARKETPLACE_TENANT_ID, host_org_id=uuid.uuid4(),
        class_id="agx-large", serial="reusable", host_name="box", enrolled=True,
        wg_public_key=base64.b64encode(bytes(range(32))).decode(),
        device_secret_hash="hash", enroll_token_hash="once",
        path_a=PathAAttest(sku="AGX", vendor="NVIDIA", module="AGX",
                          intake_result="accepted", identity="real-hardware"),
        created_at=datetime.now(UTC),
    )
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device
    assert store.serial_taken(MARKETPLACE_TENANT_ID, "reusable")
    retired = await deenroll_device(store, MARKETPLACE_TENANT_ID, device.id)
    replica = HypermeshStore(persist)
    restored = replica.devices_for(MARKETPLACE_TENANT_ID)[device.id]
    assert restored.archived_at == retired.archived_at
    assert restored.wg_public_key == device.wg_public_key
    assert not restored.enrolled
    assert restored.device_secret_hash is None
    assert restored.enroll_token_hash is None
    assert not replica.serial_taken(MARKETPLACE_TENANT_ID, "reusable")


@pytest.mark.asyncio
async def test_enrollment_binds_name_and_key_and_refuses_key_replacement(http_client, tenant_headers):
    from host_fixture import FYBER_AGX_DEVICE_ID

    endpoint = f"/api/v1/hypermesh/devices/{FYBER_AGX_DEVICE_ID}/enroll-token"
    minted = await http_client.post(endpoint, headers=tenant_headers)
    assert minted.status_code == 200, minted.text
    token = minted.json()["enroll_token"]
    key = base64.b64encode(bytes(range(32))).decode()
    body = {"enroll_token": token, "host_name": "reported-box", "wg_public_key": key}
    invalid = await http_client.post(
        "/api/v1/hypermesh/agent/enroll", headers=tenant_headers,
        json={**body, "wg_public_key": base64.b64encode(bytes(32)).decode()},
    )
    assert invalid.status_code == 422
    enrolled = await http_client.post(
        "/api/v1/hypermesh/agent/enroll", headers=tenant_headers, json=body,
    )
    assert enrolled.status_code == 200, enrolled.text
    rows = await http_client.get("/api/v1/hypermesh/devices", headers=tenant_headers)
    discovered = enrolled_host(rows.json(), "reported-box")
    assert discovered["id"] == str(FYBER_AGX_DEVICE_ID)

    minted = await http_client.post(endpoint, headers=tenant_headers)
    assert minted.status_code == 200
    replaced = await http_client.post(
        "/api/v1/hypermesh/agent/enroll", headers=tenant_headers,
        json={**body, "enroll_token": minted.json()["enroll_token"],
              "wg_public_key": base64.b64encode(bytes(reversed(range(32)))).decode()},
    )
    assert replaced.status_code == 409
    assert "retire and register" in replaced.json()["detail"]


@pytest.mark.asyncio
async def test_cross_tenant_archived_key_returns_409_without_consuming_token(
    http_client, app, tenant_headers
):
    from host_fixture import FYBER_AGX_DEVICE_ID

    store = app.state.hm_store
    original = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    copied_key = base64.b64encode(bytes(range(32))).decode()
    other_tenant = uuid.uuid4()
    retired = original.model_copy(update={
        "id": uuid.uuid4(), "tenant_id": other_tenant, "serial": "retired-other-tenant",
        "enrolled": False, "archived_at": datetime.now(UTC), "wg_public_key": copied_key,
    })
    store.devices_for(other_tenant)[retired.id] = retired
    minted = await http_client.post(
        f"/api/v1/hypermesh/devices/{original.id}/enroll-token", headers=tenant_headers,
    )
    assert minted.status_code == 200
    before = store.devices_for(MARKETPLACE_TENANT_ID)[original.id].model_dump()
    body = {"enroll_token": minted.json()["enroll_token"],
            "host_name": "new-box", "wg_public_key": copied_key}
    refused = await http_client.post(
        "/api/v1/hypermesh/agent/enroll", headers=tenant_headers, json=body,
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == "WireGuard key already registered; generate a fresh key"
    # Inspect the raw cache before any reload could conceal a failed write.
    assert store.devices[MARKETPLACE_TENANT_ID][original.id].model_dump() == before
    assert store.devices_for(MARKETPLACE_TENANT_ID)[original.id].model_dump() == before
    body["wg_public_key"] = base64.b64encode(bytes(reversed(range(32)))).decode()
    retried = await http_client.post(
        "/api/v1/hypermesh/agent/enroll", headers=tenant_headers, json=body,
    )
    assert retried.status_code == 200, retried.text


def test_racing_key_claims_leave_loser_cache_and_persistence_unchanged():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from host_fixture import FYBER_AGX_DEVICE_ID
    from hypermesh_service.persist import WireGuardKeyConflict

    persist = MemoryPersistSession()
    initial = new_seeded_store(persist)
    first = initial.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    second = first.model_copy(update={
        "id": uuid.uuid4(), "tenant_id": uuid.uuid4(), "serial": "another-host",
    })
    initial.devices_for(second.tenant_id)[second.id] = second
    replicas = [HypermeshStore(persist), HypermeshStore(persist)]
    barrier = Barrier(2)
    key = base64.b64encode(bytes(range(32))).decode()

    def claim(index, device):
        view = replicas[index].devices_for(device.tenant_id)
        before = view[device.id].model_dump()
        barrier.wait(timeout=5)
        try:
            view[device.id] = device.model_copy(update={"wg_public_key": key})
        except WireGuardKeyConflict:
            assert replicas[index].devices[device.tenant_id][device.id].model_dump() == before
            assert replicas[index].devices_for(device.tenant_id)[device.id].model_dump() == before
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(claim, 0, first), pool.submit(claim, 1, second)]
        assert sorted(f.result(timeout=10) for f in futures) == [False, True]


@pytest.mark.parametrize("phase", ["merge", "commit"])
@pytest.mark.parametrize("constraint", ["uq_hm_devices_wg_key", "unrelated_constraint"])
def test_sql_unique_conflict_rolls_back_and_only_translates_key_index(phase, constraint):
    from types import SimpleNamespace
    from sqlalchemy.exc import IntegrityError
    from host_fixture import FYBER_AGX_DEVICE_ID
    from hypermesh_service.persist import SqlPersistSession, WireGuardKeyConflict, dump_for_persist

    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    original = Exception("database rejected a write")
    original.diag = SimpleNamespace(constraint_name=constraint)
    failure = IntegrityError("write", {}, original)

    class Session:
        rolled_back = False
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def execute(self, *args):
            return None
        def merge(self, *args):
            if phase == "merge":
                raise failure
            return args[0]  # Session.merge returns the mapped target instance.
        def flush(self):
            pass
        def commit(self):
            if phase == "commit":
                raise failure
        def rollback(self):
            self.rolled_back = True

    session = Session()
    persist = SqlPersistSession(lambda: session)
    expected = WireGuardKeyConflict if constraint == "uq_hm_devices_wg_key" else IntegrityError
    with pytest.raises(expected):
        persist.upsert("devices", device.tenant_id, device.id, dump_for_persist(device))
    assert session.rolled_back
