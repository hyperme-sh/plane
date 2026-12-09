"""In-process read-through cache for public Hypermesh listings.

This cache lives in each Plane process. A write clears only the process that
wrote it. Every other
replica may serve the previous value until its TTL expires. The TTL is at
most 15 seconds (``HYPERMESH_READ_CACHE_TTL_S``, default 10, floor 5). NaN
and infinities fall back to 10. A configurable entry cap (default 256,
``HYPERMESH_READ_CACHE_MAX_ENTRIES``) evicts the least-recently used key
after expired entries are swept.

``pick_device``, lease create/start/end, checkout, contracts, payments, auth,
and operator device payloads do not read this cache. ``GET /devices`` returns
serial and org fields, so it stays on the live ``devices_for`` reload.

The metrics registrar exports ``samples()`` on scrape. This module does not
import a metrics client.
"""

from __future__ import annotations

import math
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Protocol

from hypermesh_service.events import (
    LEASE_ENDED_V1,
    LEASE_FAILED_V1,
    LEASE_STARTED_V1,
)

_DEFAULT_TTL_S = 10.0
_MIN_TTL_S = 5.0
_MAX_TTL_S = 15.0
# A few public scopes times active tenants. Far below a tenant-header flood.
_DEFAULT_MAX_ENTRIES = 256

HITS_TOTAL = "hypermesh_read_cache_hits_total"
MISSES_TOTAL = "hypermesh_read_cache_misses_total"
INVALIDATIONS_TOTAL = "hypermesh_read_cache_invalidations_total"

READ_CACHE_METRIC_NAMES = (HITS_TOTAL, MISSES_TOTAL, INVALIDATIONS_TOTAL)

# Public listings that share a device or catalog snapshot.
SCOPE_NODES = "nodes"
SCOPE_HOSTS = "hosts"
SCOPE_CATALOG = "catalog"
SCOPE_CLASSES = "classes"

_DEVICE_SCOPES = frozenset({SCOPE_NODES, SCOPE_HOSTS})
_CATALOG_SCOPES = frozenset({SCOPE_CATALOG, SCOPE_HOSTS, SCOPE_CLASSES})
_CLASS_SCOPES = frozenset({SCOPE_CLASSES, SCOPE_CATALOG, SCOPE_NODES})
_LEASE_SCOPES = frozenset({SCOPE_NODES, SCOPE_HOSTS})

_EVENT_SCOPES: dict[str, frozenset[str]] = {
    LEASE_STARTED_V1: _LEASE_SCOPES,
    LEASE_ENDED_V1: _LEASE_SCOPES,
    LEASE_FAILED_V1: _LEASE_SCOPES,
}


def resolve_read_cache_ttl_s(raw: str | None = None) -> float:
    """TTL in seconds. Missing, non-finite, or unparsable values use 10.

    Finite values outside 5–15 clamp to that range. 15 seconds is the
    longest another replica may serve a stale listing. NaN and infinities
    fall back to the default instead of being clamped.
    """

    if raw is None or str(raw).strip() == "":
        return _DEFAULT_TTL_S
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return _DEFAULT_TTL_S
    if not math.isfinite(value):
        return _DEFAULT_TTL_S
    if value < _MIN_TTL_S:
        return _MIN_TTL_S
    if value > _MAX_TTL_S:
        return _MAX_TTL_S
    return value


def resolve_read_cache_max_entries(raw: str | None = None) -> int:
    """Entry cap. Missing, unparsable, or non-positive values use 256."""

    if raw is None or str(raw).strip() == "":
        return _DEFAULT_MAX_ENTRIES
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return _DEFAULT_MAX_ENTRIES
    if value < 1:
        return _DEFAULT_MAX_ENTRIES
    return value


def cache_key(scope: str, tenant_id: uuid.UUID, extra: str = "") -> str:
    return f"{scope}|{tenant_id}|{extra}"


def scopes_for_table(table: str) -> frozenset[str]:
    """Scopes a persist write should drop. Lease rows are not in this map.

    Lease start and end invalidate through the event helper so a usage tick
    does not flush the public listings.
    """

    if table == "devices":
        return _DEVICE_SCOPES
    if table == "catalog":
        return _CATALOG_SCOPES
    if table == "classes":
        return _CLASS_SCOPES
    return frozenset()


def scopes_for_event(event_type: str) -> frozenset[str]:
    """Scopes a lease boundary drops on this replica. Unknown types do nothing.

    Device, catalog, and class writes use ``invalidate_table`` on the writer.
    Other replicas are not notified.
    """

    return _EVENT_SCOPES.get(event_type, frozenset())


@dataclass(frozen=True)
class CounterSample:
    """One monotonic counter a Prometheus registrar can export as-is."""

    name: str
    labels: tuple[tuple[str, str], ...]
    value: int


class ReadCacheMetrics(Protocol):
    """Stable surface for the upcoming ``/metrics`` registrar."""

    def counters(self) -> Mapping[str, int]: ...

    def samples(self) -> tuple[CounterSample, ...]: ...


class ReadCache(ReadCacheMetrics, Protocol):
    @property
    def generation(self) -> int: ...

    def get(self, key: str) -> object | None: ...

    def put(self, key: str, value: object, *, generation: int) -> None: ...

    def invalidate(
        self, *, scopes: AbstractSet[str], tenant_id: uuid.UUID | None
    ) -> None: ...


@dataclass
class _Entry:
    value: object
    stored_at: float
    scope: str
    tenant: str


def _split_key(key: str) -> tuple[str, str]:
    scope, _, rest = key.partition("|")
    tenant, _, _extra = rest.partition("|")
    return scope, tenant


def _freeze(value: object) -> object:
    if isinstance(value, list):
        return tuple(value)
    return value


def _materialize(value: object) -> object:
    if isinstance(value, tuple):
        return list(value)
    return value


class InProcessTtlCache:
    """Process-local TTL map. Safe for the request thread and the event tail."""

    def __init__(
        self,
        ttl_s: float = _DEFAULT_TTL_S,
        *,
        max_entries: int = _DEFAULT_MAX_ENTRIES,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._ttl_s = float(ttl_s)
        self._max_entries = int(max_entries)
        if self._max_entries < 1:
            self._max_entries = _DEFAULT_MAX_ENTRIES
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._generation = 0
        self._entries: OrderedDict[str, _Entry] = OrderedDict()
        self._hits = 0
        self._misses = 0
        self._invalidations = 0
        self._hits_by_scope: dict[str, int] = {}
        self._misses_by_scope: dict[str, int] = {}

    @property
    def ttl_s(self) -> float:
        return self._ttl_s

    @property
    def max_entries(self) -> int:
        return self._max_entries

    @property
    def entry_count(self) -> int:
        with self._lock:
            return len(self._entries)

    def _sweep_expired_locked(self, now: float) -> None:
        expired = [
            key
            for key, entry in self._entries.items()
            if now >= entry.stored_at + self._ttl_s
        ]
        for key in expired:
            del self._entries[key]

    def _evict_overflow_locked(self) -> None:
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def get(self, key: str) -> object | None:
        now = self._clock()
        scope, _tenant = _split_key(key)
        with self._lock:
            self._sweep_expired_locked(now)
            entry = self._entries.get(key)
            if entry is None:
                self._misses += 1
                self._misses_by_scope[scope] = self._misses_by_scope.get(scope, 0) + 1
                return None
            self._entries.move_to_end(key)
            self._hits += 1
            self._hits_by_scope[scope] = self._hits_by_scope.get(scope, 0) + 1
            return _materialize(entry.value)

    def put(self, key: str, value: object, *, generation: int) -> None:
        """Store ``value`` only when ``generation`` is still current.

        Expired rows are dropped before the new value is inserted. If the
        map is still over the cap, the least-recently used key goes.
        """

        scope, tenant = _split_key(key)
        stored = _freeze(value)
        with self._lock:
            if generation != self._generation:
                return
            now = self._clock()
            self._sweep_expired_locked(now)
            self._entries[key] = _Entry(
                value=stored,
                stored_at=now,
                scope=scope,
                tenant=tenant,
            )
            self._entries.move_to_end(key)
            self._evict_overflow_locked()

    def invalidate(
        self, *, scopes: AbstractSet[str], tenant_id: uuid.UUID | None
    ) -> None:
        wanted = set(scopes)
        tenant = None if tenant_id is None else str(tenant_id)
        with self._lock:
            self._generation += 1
            self._invalidations += 1
            drop = [
                key
                for key, entry in self._entries.items()
                if entry.scope in wanted and (tenant is None or entry.tenant == tenant)
            ]
            for key in drop:
                del self._entries[key]

    def counters(self) -> Mapping[str, int]:
        with self._lock:
            return {
                "hits": self._hits,
                "misses": self._misses,
                "invalidations": self._invalidations,
            }

    def samples(self) -> tuple[CounterSample, ...]:
        """Hit and miss counters labeled by scope, plus invalidations.

        Summing a hit or miss name across ``scope`` is the process total.
        """

        with self._lock:
            scopes = sorted(set(self._hits_by_scope) | set(self._misses_by_scope))
            labeled: list[CounterSample] = []
            for scope in scopes:
                labels = (("scope", scope),)
                labeled.append(
                    CounterSample(
                        HITS_TOTAL, labels, self._hits_by_scope.get(scope, 0)
                    )
                )
                labeled.append(
                    CounterSample(
                        MISSES_TOTAL, labels, self._misses_by_scope.get(scope, 0)
                    )
                )
            labeled.append(
                CounterSample(INVALIDATIONS_TOTAL, (), self._invalidations)
            )
            return tuple(labeled)


def read_through[T](cache: ReadCache, key: str, load: Callable[[], T]) -> T:
    """Return the cached value, or ``load()`` and store it for this generation."""

    hit = cache.get(key)
    if hit is not None:
        return hit  # type: ignore[return-value]
    generation = cache.generation
    value = load()
    cache.put(key, value, generation=generation)
    return value


def invalidate_table(
    cache: ReadCache, table: str, tenant_id: uuid.UUID
) -> None:
    scopes = scopes_for_table(table)
    if scopes:
        cache.invalidate(scopes=scopes, tenant_id=tenant_id)


def apply_bus_event(
    cache: ReadCache, event_type: str, tenant_id: uuid.UUID | None
) -> bool:
    """Drop this replica's listings for a lease boundary the writer just published."""

    scopes = scopes_for_event(event_type)
    if not scopes:
        return False
    cache.invalidate(scopes=scopes, tenant_id=tenant_id)
    return True


def device_list_is_public(view: str | None) -> bool:
    """True only for a public device projection.

    The operator list and ``view=portal`` carry serial and org. Those stay
    on the live reload with ``Cache-Control: private, no-store``.
    """

    _ = view
    return False
