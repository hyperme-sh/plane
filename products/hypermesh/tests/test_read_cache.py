from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID
"""TTL, invalidation, and never-cache behavior for public Hypermesh reads."""


import uuid
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException

from hypermesh_service.domain.models import LeaseCreate, LeaseKind
from hypermesh_service.events import (
    LEASE_ENDED_V1,
    LEASE_STARTED_V1,
)
from hypermesh_service.leases import list_public_nodes, pick_device
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.read_cache import (
    HITS_TOTAL,
    INVALIDATIONS_TOTAL,
    MISSES_TOTAL,
    InProcessTtlCache,
    apply_bus_event,
    cache_key,
    device_list_is_public,
    read_through,
    resolve_read_cache_max_entries,
    resolve_read_cache_ttl_s,
)
from hypermesh_service.read_headers import (
    PRIVATE_NO_STORE,
    PUBLIC_CATALOG,
    PUBLIC_CLASSES,
    PUBLIC_NODES,
    policy_for,
)
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.store import new_seeded_store


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class CountingPersist(MemoryPersistSession):
    def __init__(self) -> None:
        super().__init__()
        self.device_loads = 0

    def load_rows(self, table: str, tenant_id: uuid.UUID):
        if table == "devices":
            self.device_loads += 1
        return super().load_rows(table, tenant_id)


def _p1_body() -> LeaseCreate:
    return LeaseCreate(request_id=uuid.uuid4(),
        kind=LeaseKind.P1_HARDWARE,
        class_id="agx-large",
    )


def test_ttl_expires_and_serves_until_then() -> None:
    clock = _Clock()
    cache = InProcessTtlCache(ttl_s=10, clock=clock)
    key = cache_key("nodes", MARKETPLACE_TENANT_ID)
    calls = {"n": 0}

    def load() -> list[str]:
        calls["n"] += 1
        return [f"v{calls['n']}"]

    assert read_through(cache, key, load) == ["v1"]
    clock.now = 9.9
    assert read_through(cache, key, load) == ["v1"]
    assert calls["n"] == 1
    clock.now = 10
    assert read_through(cache, key, load) == ["v2"]
    assert calls["n"] == 2
    assert cache.counters()["hits"] == 1
    assert cache.counters()["misses"] == 2


def test_lru_cap_evicts_oldest_and_sweeps_expired() -> None:
    clock = _Clock()
    cache = InProcessTtlCache(ttl_s=10, max_entries=2, clock=clock)
    oldest = cache_key("classes", uuid.uuid4())
    middle = cache_key("classes", uuid.uuid4())
    newest = cache_key("classes", uuid.uuid4())
    read_through(cache, oldest, lambda: ["a"])
    read_through(cache, middle, lambda: ["b"])
    read_through(cache, newest, lambda: ["c"])
    assert cache.entry_count == 2
    assert cache.get(oldest) is None
    assert cache.get(middle) == ["b"]
    # Touching middle makes it newer than newest, so the next insert drops newest.
    fresh = cache_key("classes", uuid.uuid4())
    read_through(cache, fresh, lambda: ["d"])
    assert cache.get(newest) is None
    assert cache.get(middle) == ["b"]
    assert cache.get(fresh) == ["d"]

    clock.now = 10
    read_through(cache, cache_key("classes", uuid.uuid4()), lambda: ["e"])
    assert cache.entry_count == 1
    assert cache.get(middle) is None
    assert cache.get(fresh) is None


def test_max_entries_defaults_when_unset_or_invalid() -> None:
    assert resolve_read_cache_max_entries(None) == 256
    assert resolve_read_cache_max_entries("") == 256
    assert resolve_read_cache_max_entries("0") == 256
    assert resolve_read_cache_max_entries("-3") == 256
    assert resolve_read_cache_max_entries("nope") == 256
    assert resolve_read_cache_max_entries("128") == 128


def test_ttl_clamps_to_five_through_fifteen() -> None:
    assert resolve_read_cache_ttl_s(None) == 10
    assert resolve_read_cache_ttl_s("") == 10
    assert resolve_read_cache_ttl_s("10") == 10
    assert resolve_read_cache_ttl_s("5") == 5
    assert resolve_read_cache_ttl_s("15") == 15
    assert resolve_read_cache_ttl_s("1") == 5
    assert resolve_read_cache_ttl_s("30") == 15
    assert resolve_read_cache_ttl_s("nope") == 10
    assert resolve_read_cache_ttl_s("nan") == 10
    assert resolve_read_cache_ttl_s("NaN") == 10
    assert resolve_read_cache_ttl_s("inf") == 10
    assert resolve_read_cache_ttl_s("+inf") == 10
    assert resolve_read_cache_ttl_s("-inf") == 10
    assert resolve_read_cache_ttl_s("Infinity") == 10


def test_returned_list_does_not_mutate_the_cached_value() -> None:
    cache = InProcessTtlCache(ttl_s=10, clock=lambda: 0)
    key = cache_key("classes", MARKETPLACE_TENANT_ID)
    first = read_through(cache, key, lambda: ["agx-large"])
    first.append("extra")
    assert read_through(cache, key, lambda: ["fresh"]) == ["agx-large"]


def test_heartbeat_write_drops_nodes_before_ttl() -> None:
    clock = _Clock()
    persist = CountingPersist()
    store = new_seeded_store(persist)
    cache = InProcessTtlCache(ttl_s=10, clock=clock)
    store.read_cache = cache
    key = cache_key("nodes", MARKETPLACE_TENANT_ID)
    read_through(cache, key, lambda: list_public_nodes(store, MARKETPLACE_TENANT_ID))
    after_fill = persist.device_loads
    clock.now = 1
    read_through(cache, key, lambda: list_public_nodes(store, MARKETPLACE_TENANT_ID))
    assert persist.device_loads == after_fill

    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    from datetime import UTC, datetime

    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device.model_copy(
        update={"last_heartbeat_at": datetime.now(UTC)}
    )
    assert cache.get(key) is None
    again = read_through(cache, key, lambda: list_public_nodes(store, MARKETPLACE_TENANT_ID))
    assert any(row.public_label.startswith("agx-large") for row in again)


def test_catalog_write_drops_catalog_and_keeps_nodes() -> None:
    clock = _Clock()
    store = new_seeded_store()
    cache = InProcessTtlCache(ttl_s=10, clock=clock)
    store.read_cache = cache
    nodes = cache_key("nodes", MARKETPLACE_TENANT_ID)
    catalog = cache_key("catalog", MARKETPLACE_TENANT_ID)
    read_through(cache, nodes, lambda: ["node"])
    read_through(cache, catalog, lambda: ["cat"])
    row = store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    store.catalog_for(MARKETPLACE_TENANT_ID)[row.id] = row.model_copy(
        update={"artifact_name": "renamed"}
    )
    assert cache.get(catalog) is None
    assert cache.get(nodes) == ["node"]


def test_lease_events_drop_nodes_and_hosts_only() -> None:
    cache = InProcessTtlCache(ttl_s=10, clock=lambda: 0)
    tenant = MARKETPLACE_TENANT_ID
    read_through(cache, cache_key("nodes", tenant), lambda: ["n"])
    read_through(cache, cache_key("hosts", tenant, "llama"), lambda: ["h"])
    read_through(cache, cache_key("catalog", tenant), lambda: ["c"])
    assert apply_bus_event(cache, LEASE_STARTED_V1, tenant) is True
    assert cache.get(cache_key("nodes", tenant)) is None
    assert cache.get(cache_key("hosts", tenant, "llama")) is None
    assert cache.get(cache_key("catalog", tenant)) == ["c"]
    read_through(cache, cache_key("nodes", tenant), lambda: ["n2"])
    assert apply_bus_event(cache, LEASE_ENDED_V1, tenant) is True
    assert cache.get(cache_key("nodes", tenant)) is None
    assert apply_bus_event(cache, "payment.succeeded.v3", tenant) is False
    assert cache.counters()["invalidations"] == 2


def test_stale_put_after_invalidation_is_dropped() -> None:
    cache = InProcessTtlCache(ttl_s=10, clock=lambda: 0)
    key = cache_key("nodes", MARKETPLACE_TENANT_ID)
    generation = cache.generation
    cache.invalidate(scopes=frozenset({"nodes"}), tenant_id=MARKETPLACE_TENANT_ID)
    cache.put(key, ["stale"], generation=generation)
    assert cache.get(key) is None


def test_samples_are_labeled_for_a_metrics_registrar() -> None:
    cache = InProcessTtlCache(ttl_s=10, clock=lambda: 0)
    key = cache_key("nodes", MARKETPLACE_TENANT_ID)
    read_through(cache, key, lambda: ["n"])
    read_through(cache, key, lambda: ["n"])
    names = {sample.name for sample in cache.samples()}
    assert names == {HITS_TOTAL, MISSES_TOTAL, INVALIDATIONS_TOTAL}
    hits = [
        sample
        for sample in cache.samples()
        if sample.name == HITS_TOTAL and sample.labels == (("scope", "nodes"),)
    ]
    assert hits[0].value == 1


def test_pick_device_and_devices_for_stay_uncached() -> None:
    assert device_list_is_public(None) is False
    assert device_list_is_public("portal") is False
    persist = CountingPersist()
    store = new_seeded_store(persist)
    cache = InProcessTtlCache(ttl_s=10, clock=lambda: 0)
    store.read_cache = cache
    key = cache_key("nodes", MARKETPLACE_TENANT_ID)
    read_through(cache, key, lambda: list_public_nodes(store, MARKETPLACE_TENANT_ID))
    warm = persist.device_loads
    read_through(cache, key, lambda: list_public_nodes(store, MARKETPLACE_TENANT_ID))
    assert persist.device_loads == warm

    before = persist.device_loads
    store.devices_for(MARKETPLACE_TENANT_ID)
    store.devices_for(MARKETPLACE_TENANT_ID)
    assert persist.device_loads == before + 2

    before = persist.device_loads
    for _ in range(2):
        try:
            pick_device(store, MARKETPLACE_TENANT_ID, _p1_body())
        except HTTPException:
            pass
    assert persist.device_loads >= before + 2


def test_header_policy_splits_public_reads_from_private_paths() -> None:
    assert policy_for("GET", "/api/v1/hypermesh/catalog") is not None
    assert policy_for("GET", "/api/v1/hypermesh/catalog").cache_control == PUBLIC_CATALOG
    assert policy_for("GET", "/api/v1/hypermesh/classes").cache_control == PUBLIC_CLASSES
    assert policy_for("GET", "/api/v1/hypermesh/nodes/").cache_control == PUBLIC_NODES
    for path in (
        "/api/v1/hypermesh/devices",
        "/api/v1/hypermesh/renter/hosts",
        "/api/v1/hypermesh/leases",
        "/api/v1/hypermesh/agent/heartbeat",
    ):
        assert policy_for("GET", path).cache_control == PRIVATE_NO_STORE
    assert policy_for("POST", "/api/v1/hypermesh/leases").cache_control == PRIVATE_NO_STORE
    assert policy_for("POST", "/api/v1/hypermesh/agent/heartbeat").cache_control == (
        PRIVATE_NO_STORE
    )
    assert policy_for("GET", "/api/v1/health") is None


@pytest.mark.asyncio
async def test_writer_clears_local_cache_without_a_bus_event(
    http_client, app, event_sink
) -> None:
    store = app.state.hm_store
    cache = app.state.hm_read_cache
    tenant = MARKETPLACE_TENANT_ID
    nodes = cache_key("nodes", tenant)
    catalog_key = cache_key("catalog", tenant)
    classes_key = cache_key("classes", tenant)
    read_through(cache, nodes, lambda: ["n"])
    read_through(cache, catalog_key, lambda: ["c"])
    read_through(cache, classes_key, lambda: ["k"])
    before = list(event_sink)

    catalog = store.catalog_for(tenant)[CATALOG_LLAMA_8B]
    store.catalog_for(tenant)[catalog.id] = catalog.model_copy(
        update={"artifact_name": "local-only"}
    )
    assert cache.get(catalog_key) is None
    assert cache.get(classes_key) is None
    assert cache.get(nodes) == ["n"]

    read_through(cache, catalog_key, lambda: ["c2"])
    read_through(cache, classes_key, lambda: ["k2"])
    hw = store.classes_for(tenant)["agx-large"]
    store.classes_for(tenant)[hw.id] = hw.model_copy(
        update={"hourly_rate_cents": hw.hourly_rate_cents}
    )
    assert cache.get(classes_key) is None
    assert cache.get(catalog_key) is None
    assert cache.get(nodes) is None

    read_through(cache, nodes, lambda: ["n2"])
    device = store.devices_for(tenant)[FYBER_AGX_DEVICE_ID]
    store.devices_for(tenant)[device.id] = device.model_copy(
        update={"last_heartbeat_at": datetime.now(UTC)}
    )
    assert cache.get(nodes) is None

    assert event_sink == before
    assert not any("catalog.changed" in event["event_type"] for event in event_sink)
    assert not hasattr(app.state, "read_cache_consumer")


@pytest.mark.asyncio
async def test_two_thousand_tenant_headers_stay_under_the_entry_cap(http_client, app) -> None:
    cache = app.state.hm_read_cache
    assert cache.max_entries < 2000
    for _ in range(2000):
        response = await http_client.get(
            "/api/v1/hypermesh/classes",
            headers={"X-Tenant-ID": str(uuid.uuid4())},
        )
        assert response.status_code == 200
    assert cache.entry_count <= cache.max_entries
    assert cache.entry_count == cache.max_entries


@pytest.mark.asyncio
async def test_public_reads_send_etag_and_honor_if_none_match(http_client, app) -> None:
    catalog = await http_client.get("/api/v1/hypermesh/catalog")
    assert catalog.status_code == 200
    assert catalog.headers["cache-control"] == PUBLIC_CATALOG
    assert "x-tenant-id" in catalog.headers["vary"].lower()
    etag = catalog.headers["etag"]
    again = await http_client.get("/api/v1/hypermesh/catalog")
    assert again.headers["etag"] == etag
    assert app.state.hm_read_cache.counters()["hits"] >= 1
    not_modified = await http_client.get(
        "/api/v1/hypermesh/catalog",
        headers={"If-None-Match": etag},
    )
    assert not_modified.status_code == 304
    assert not_modified.content == b""
    assert not_modified.headers["etag"] == etag
    assert not_modified.headers["cache-control"] == PUBLIC_CATALOG

    classes = await http_client.get("/api/v1/hypermesh/classes")
    assert classes.headers["cache-control"] == PUBLIC_CLASSES
    nodes = await http_client.get("/api/v1/hypermesh/nodes")
    assert nodes.headers["cache-control"] == PUBLIC_NODES

    store = app.state.hm_store
    row = store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    store.catalog_for(MARKETPLACE_TENANT_ID)[row.id] = row.model_copy(
        update={"artifact_name": "cache-bust", "certified": True}
    )
    fresh = await http_client.get("/api/v1/hypermesh/catalog")
    assert fresh.status_code == 200
    assert fresh.headers["etag"] != etag
    assert any(item["artifact_name"] == "cache-bust" for item in fresh.json())


@pytest.mark.asyncio
async def test_nodes_refresh_on_heartbeat_inside_ttl(http_client, app) -> None:
    from datetime import UTC, datetime

    first = await http_client.get("/api/v1/hypermesh/nodes")
    assert first.status_code == 200
    second = await http_client.get("/api/v1/hypermesh/nodes")
    assert second.headers["etag"] == first.headers["etag"]
    store = app.state.hm_store
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device.model_copy(
        update={"last_heartbeat_at": datetime.now(UTC)}
    )
    third = await http_client.get("/api/v1/hypermesh/nodes")
    assert third.status_code == 200
    assert third.headers["etag"] != first.headers["etag"]
    assert any(row["online"] for row in third.json())


@pytest.mark.asyncio
async def test_never_cache_paths_reload_and_stay_private(
    http_client, app, tenant_headers
) -> None:
    store = app.state.hm_store
    persist = store._persist
    calls = {"devices": 0}
    original = persist.load_rows

    def wrapped(table: str, tenant_id: uuid.UUID, *, strict: bool = False):
        if table == "devices":
            calls["devices"] += 1
        return original(table, tenant_id, strict=strict)

    persist.load_rows = wrapped
    cache = app.state.hm_read_cache
    hits = cache.counters()["hits"]

    anonymous = await http_client.get("/api/v1/hypermesh/devices")
    assert anonymous.status_code == 400
    assert anonymous.headers["cache-control"] == PRIVATE_NO_STORE

    listed = await http_client.get("/api/v1/hypermesh/devices", headers=tenant_headers)
    assert listed.status_code == 200
    assert listed.headers["cache-control"] == PRIVATE_NO_STORE
    assert "etag" not in listed.headers
    portal = await http_client.get(
        "/api/v1/hypermesh/devices?view=portal", headers=tenant_headers
    )
    assert portal.status_code == 200
    assert portal.headers["cache-control"] == PRIVATE_NO_STORE
    assert calls["devices"] >= 2

    hosts = await http_client.get("/api/v1/hypermesh/renter/hosts", headers=tenant_headers)
    assert hosts.status_code == 200
    assert hosts.headers["cache-control"] == PRIVATE_NO_STORE
    hosts_again = await http_client.get(
        "/api/v1/hypermesh/renter/hosts", headers=tenant_headers
    )
    assert hosts_again.json() == hosts.json()
    assert cache.counters()["hits"] > hits

    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={},
    )
    assert created.status_code == 422
    assert created.headers["cache-control"] == PRIVATE_NO_STORE

    beat = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=tenant_headers,
        json={},
    )
    assert beat.headers["cache-control"] == PRIVATE_NO_STORE
