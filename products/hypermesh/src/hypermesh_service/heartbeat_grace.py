"""Bounded wait for the next host heartbeat after a plane restart.

A host that is already past the fleet stale window is not eligible. When
the miss is shorter than one heartbeat interval plus a margin, or this
process has only just started and the host was alive before boot, placement
and lease start wait for one fresh beat. A recent WireGuard handshake inside
that window is a reason to wait. It is never eligibility.

The wait polls device rows off the event loop, one shared read per tenant
per poll, and wakes only the waiters for that host. Other replicas wake
through ``pg_notify`` on ``hypermesh_device_heartbeat``. That notify does
not insert a durable row, and the call times out after 2 seconds.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import threading
import uuid
import weakref
from datetime import UTC, datetime, timedelta
from typing import Any

from hypermesh_service.domain.models import Device
from hypermesh_service.fleet_health import (
    reported_handshake_age,
    DEFAULT_HEARTBEAT_STALE_S,
    device_is_heartbeat_stale,
    ensure_fleet_health_config,
    heartbeat_is_stale,
)
from hypermesh_service.store import HypermeshStore

logger = logging.getLogger(__name__)

HEARTBEAT_CHANNEL = "hypermesh_device_heartbeat"
CODE_HOST_UNAVAILABLE_TRANSIENT = "host_unavailable_transient"
HOST_UNAVAILABLE_DETAIL = "host heartbeat is not fresh"
REASON_HEARTBEAT = "heartbeat_grace"
REASON_PLANE_BOOT = "plane_boot"
REASON_HANDSHAKE = "wireguard_handshake"

DEFAULT_GRACE_S = 35.0
DEFAULT_GRACE_WAIT_S = 35.0
DEFAULT_GRACE_POLL_S = 1.0
DEFAULT_WG_HANDSHAKE_FRESH_S = 180.0
DEFAULT_MAX_WAITERS = 64
DEFAULT_MAX_WAITERS_PER_DEVICE = 64
_NOTIFY_TIMEOUT_S = 2.0

_PROCESS_STARTED_AT = datetime.now(UTC)
_DEVICE_EVENTS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[tuple[uuid.UUID, uuid.UUID], asyncio.Event]
] = weakref.WeakKeyDictionary()
_WAITER_LOCK = threading.Lock()
_WAITERS_GLOBAL = 0
_WAITERS_PER_DEVICE: dict[tuple[uuid.UUID, uuid.UUID], int] = {}


class HostUnavailableTransient(Exception):
    """No fresh heartbeat after the grace window. Not a lease conflict."""

    status_code = 503
    code = CODE_HOST_UNAVAILABLE_TRANSIENT
    detail = HOST_UNAVAILABLE_DETAIL

    def __init__(self, retry_after_s: int) -> None:
        self.retry_after_s = retry_after_s
        super().__init__(self.code)


def process_started_at() -> datetime:
    return _PROCESS_STARTED_AT


def set_process_started_at(moment: datetime) -> None:
    """Test and process-start hook. Production sets this when the app starts."""

    global _PROCESS_STARTED_AT
    _PROCESS_STARTED_AT = moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if value < 0:
        return default
    return value


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    if value < 1:
        return default
    return value


def max_waiters() -> int:
    """Process-wide cap. ``HYPERMESH_HEARTBEAT_GRACE_MAX_WAITERS``."""

    return _env_int("HYPERMESH_HEARTBEAT_GRACE_MAX_WAITERS", DEFAULT_MAX_WAITERS)


def max_waiters_per_device() -> int:
    """Per-host cap. ``HYPERMESH_HEARTBEAT_GRACE_MAX_WAITERS_PER_DEVICE``."""

    return _env_int(
        "HYPERMESH_HEARTBEAT_GRACE_MAX_WAITERS_PER_DEVICE",
        DEFAULT_MAX_WAITERS_PER_DEVICE,
    )


def grace_margin_s() -> float:
    """How far past the stale window still counts as one missed beat.

    Default 35s is one 30s heartbeat interval plus a small margin.
    ``HYPERMESH_HEARTBEAT_GRACE_S``.
    """

    return _env_float("HYPERMESH_HEARTBEAT_GRACE_S", DEFAULT_GRACE_S)


def grace_wait_s() -> float:
    """Upper bound on the async wait. ``HYPERMESH_HEARTBEAT_GRACE_WAIT_S``."""

    return _env_float("HYPERMESH_HEARTBEAT_GRACE_WAIT_S", DEFAULT_GRACE_WAIT_S)


def grace_poll_s() -> float:
    """Store re-read interval while waiting. ``HYPERMESH_HEARTBEAT_GRACE_POLL_S``."""

    value = _env_float("HYPERMESH_HEARTBEAT_GRACE_POLL_S", DEFAULT_GRACE_POLL_S)
    if value <= 0:
        return DEFAULT_GRACE_POLL_S
    return value


def wg_handshake_fresh_s() -> float:
    """Handshake younger than this, inside the grace window, is a wait hint.

    Not eligibility. ``HYPERMESH_WG_HANDSHAKE_FRESH_S``.
    """

    return _env_float("HYPERMESH_WG_HANDSHAKE_FRESH_S", DEFAULT_WG_HANDSHAKE_FRESH_S)


def retry_after_s() -> int:
    return max(1, int(math.ceil(grace_wait_s())))


class GraceReservation:
    """One admitted grace wait. Release it when the wait ends."""

    def __init__(self, tenant_id: uuid.UUID, device_ids: tuple[uuid.UUID, ...]) -> None:
        self.tenant_id = tenant_id
        self.device_ids = device_ids
        self._released = False

    def release(self) -> None:
        global _WAITERS_GLOBAL
        if self._released:
            return
        self._released = True
        if not self.device_ids:
            return
        with _WAITER_LOCK:
            _WAITERS_GLOBAL = max(0, _WAITERS_GLOBAL - 1)
            for device_id in self.device_ids:
                key = (self.tenant_id, device_id)
                left = _WAITERS_PER_DEVICE.get(key, 0) - 1
                if left <= 0:
                    _WAITERS_PER_DEVICE.pop(key, None)
                else:
                    _WAITERS_PER_DEVICE[key] = left


def reset_grace_waiters() -> None:
    """Drop waiter counts and cached snapshots. Tests use this between cases."""

    global _WAITERS_GLOBAL
    with _WAITER_LOCK:
        _WAITERS_GLOBAL = 0
        _WAITERS_PER_DEVICE.clear()
    _SNAPSHOTS.clear()
    _DEVICE_EVENTS.clear()


def reserve_grace_wait(
    tenant_id: uuid.UUID, device_ids: list[uuid.UUID] | set[uuid.UUID]
) -> GraceReservation | None:
    """Admit one wait, or return None when the global or per-device cap is full."""

    global _WAITERS_GLOBAL
    ids = tuple(dict.fromkeys(device_ids))
    if not ids:
        return GraceReservation(tenant_id, ())
    with _WAITER_LOCK:
        if _WAITERS_GLOBAL >= max_waiters():
            return None
        for device_id in ids:
            if _WAITERS_PER_DEVICE.get((tenant_id, device_id), 0) >= max_waiters_per_device():
                return None
        _WAITERS_GLOBAL += 1
        for device_id in ids:
            key = (tenant_id, device_id)
            _WAITERS_PER_DEVICE[key] = _WAITERS_PER_DEVICE.get(key, 0) + 1
    return GraceReservation(tenant_id, ids)


async def await_grace_window(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    device_ids: list[uuid.UUID] | set[uuid.UUID],
) -> bool:
    """Wait for a fresh beat, or raise 503 immediately when the cap is full."""

    reservation = reserve_grace_wait(tenant_id, device_ids)
    if reservation is None:
        raise HostUnavailableTransient(retry_after_s())
    try:
        return await wait_for_fresh_heartbeat(store, tenant_id, device_ids)
    finally:
        reservation.release()


def _aware(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment


def heartbeat_age_s(device: Device, now: datetime) -> float | None:
    seen = device.last_heartbeat_at
    if seen is None:
        return None
    return max(0.0, (now - _aware(seen)).total_seconds())


def _stale_window_s(store: HypermeshStore, tenant_id: uuid.UUID) -> int:
    config = ensure_fleet_health_config(store, tenant_id)
    window = config.heartbeat_stale_s
    if not isinstance(window, int) or isinstance(window, bool) or window < 1:
        return DEFAULT_HEARTBEAT_STALE_S
    return window


def plane_in_boot_grace(store: HypermeshStore, tenant_id: uuid.UUID, now: datetime) -> bool:
    """True while this process is younger than the stale window plus the margin."""

    window = _stale_window_s(store, tenant_id)
    return (now - _aware(process_started_at())).total_seconds() < window + grace_margin_s()


def host_was_alive_before_boot(store: HypermeshStore, device: Device, now: datetime) -> bool:
    """True when the last beat falls inside one stale window plus the margin before start."""

    seen = device.last_heartbeat_at
    if seen is None:
        return False
    window = _stale_window_s(store, device.tenant_id)
    cutoff = _aware(process_started_at()) - timedelta(seconds=window + grace_margin_s())
    return _aware(seen) >= cutoff


def heartbeat_within_grace(store: HypermeshStore, device: Device, now: datetime) -> bool:
    """Stale, but overdue by less than one interval plus the margin."""

    if not device_is_heartbeat_stale(store, device, now=now):
        return False
    age = heartbeat_age_s(device, now)
    if age is None:
        return False
    overdue = age - _stale_window_s(store, device.tenant_id)
    return 0 < overdue < grace_margin_s()


def handshake_age_now(store: HypermeshStore, device: Device, now: datetime) -> float | None:
    """Age of the last reported handshake, measured from now."""

    store.reload_device_health(device.tenant_id)
    health = store.device_health_for(device.tenant_id).get(device.id)
    return reported_handshake_age(health, now)


def handshake_is_recent(store: HypermeshStore, device: Device, now: datetime) -> bool:
    age = handshake_age_now(store, device, now)
    return age is not None and age < wg_handshake_fresh_s()


def wait_reasons(
    store: HypermeshStore, device: Device, *, now: datetime | None = None
) -> frozenset[str]:
    """Why a stale candidate may be waited on. Empty means decide now."""

    moment = now or datetime.now(UTC)
    if not device_is_heartbeat_stale(store, device, now=moment):
        return frozenset()
    reasons: set[str] = set()
    slight = heartbeat_within_grace(store, device, moment)
    boot = plane_in_boot_grace(store, device.tenant_id, moment) and host_was_alive_before_boot(
        store, device, moment
    )
    if slight:
        reasons.add(REASON_HEARTBEAT)
    if boot:
        reasons.add(REASON_PLANE_BOOT)
    if (slight or boot) and handshake_is_recent(store, device, moment):
        reasons.add(REASON_HANDSHAKE)
    return frozenset(reasons)


def should_wait_for_heartbeat(
    store: HypermeshStore, device: Device, *, now: datetime | None = None
) -> bool:
    return bool(wait_reasons(store, device, now=now))


class _TenantSnapshot:
    def __init__(self) -> None:
        self.expires_at = 0.0
        self.generation = 0
        self.devices: dict[uuid.UUID, Device] | None = None
        self.window = DEFAULT_HEARTBEAT_STALE_S
        self.inflight: asyncio.Future[tuple[dict[uuid.UUID, Device], int]] | None = None


_SNAPSHOTS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[uuid.UUID, _TenantSnapshot]
] = weakref.WeakKeyDictionary()


def _read_watch_state(
    store: HypermeshStore, tenant_id: uuid.UUID
) -> tuple[dict[uuid.UUID, Device], int]:
    """Load device rows and the stale window. Called off the event loop."""

    from hypermesh_service.persist import _fleet_config_from_row, devices_from_rows

    devices = devices_from_rows(store._persist.load_rows("devices", tenant_id))
    window = DEFAULT_HEARTBEAT_STALE_S
    for payload in store._persist.load_rows("fleet_health_config", tenant_id).values():
        try:
            config = _fleet_config_from_row(payload)
        except (TypeError, ValueError):
            continue
        raw = config.heartbeat_stale_s
        if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
            window = raw
            break
    return devices, window


def _expire_snapshot(tenant_id: uuid.UUID) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    table = _SNAPSHOTS.get(loop)
    if table is None:
        return
    slot = table.get(tenant_id)
    if slot is not None:
        slot.generation += 1
        slot.expires_at = 0.0


async def tenant_device_snapshot(
    store: HypermeshStore, tenant_id: uuid.UUID
) -> tuple[dict[uuid.UUID, Device], int]:
    """One device read per tenant per poll, shared by every waiter on this loop."""

    loop = asyncio.get_running_loop()
    table = _SNAPSHOTS.setdefault(loop, {})
    slot = table.get(tenant_id)
    if slot is None:
        slot = _TenantSnapshot()
        table[tenant_id] = slot
    if slot.devices is not None and loop.time() < slot.expires_at:
        return slot.devices, slot.window
    inflight = slot.inflight
    if inflight is not None and not inflight.done():
        return await inflight
    future: asyncio.Future[tuple[dict[uuid.UUID, Device], int]] = loop.create_future()
    slot.inflight = future
    generation = slot.generation
    try:
        devices, window = await asyncio.to_thread(_read_watch_state, store, tenant_id)
    except Exception as exc:
        if not future.done():
            future.set_exception(exc)
        raise
    else:
        if slot.generation == generation:
            slot.devices = devices
            slot.window = window
            slot.expires_at = loop.time() + grace_poll_s()
        if not future.done():
            future.set_result((devices, window))
        return devices, window
    finally:
        if slot.inflight is future:
            slot.inflight = None


def _device_event(tenant_id: uuid.UUID, device_id: uuid.UUID) -> asyncio.Event:
    loop = asyncio.get_running_loop()
    table = _DEVICE_EVENTS.setdefault(loop, {})
    key = (tenant_id, device_id)
    event = table.get(key)
    if event is None:
        event = asyncio.Event()
        table[key] = event
    return event


def note_heartbeat(tenant_id: uuid.UUID | None = None, device_id: uuid.UUID | None = None) -> None:
    """Wake waiters for this host on this loop. Other hosts stay asleep."""

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if tenant_id is None or device_id is None:
        return
    _expire_snapshot(tenant_id)
    event = _DEVICE_EVENTS.get(loop, {}).get((tenant_id, device_id))
    if event is not None:
        event.set()


def _snapshot_has_fresh(
    devices: dict[uuid.UUID, Device],
    window: int,
    device_ids: set[uuid.UUID],
    now: datetime,
) -> bool:
    for device_id in device_ids:
        device = devices.get(device_id)
        if device is not None and not heartbeat_is_stale(device.last_heartbeat_at, window, now):
            return True
    return False


async def _wait_device_events(events: list[asyncio.Event], timeout: float) -> bool:
    if timeout <= 0:
        return False
    if not events:
        await asyncio.sleep(timeout)
        return False
    tasks = [asyncio.create_task(event.wait()) for event in events]
    try:
        done, _pending = await asyncio.wait(
            tasks, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
        )
        return bool(done)
    finally:
        for task in tasks:
            task.cancel()


async def wait_for_fresh_heartbeat(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    device_ids: list[uuid.UUID] | set[uuid.UUID],
    *,
    timeout_s: float | None = None,
) -> bool:
    """Poll until one listed heartbeat is fresh, or the budget ends."""

    ids = set(device_ids)
    budget = grace_wait_s() if timeout_s is None else timeout_s
    poll = grace_poll_s()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget
    while True:
        devices, window = await tenant_device_snapshot(store, tenant_id)
        if _snapshot_has_fresh(devices, window, ids, datetime.now(UTC)):
            return True
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        events = [_device_event(tenant_id, device_id) for device_id in ids]
        for event in events:
            event.clear()
        devices, window = await tenant_device_snapshot(store, tenant_id)
        if _snapshot_has_fresh(devices, window, ids, datetime.now(UTC)):
            return True
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        await _wait_device_events(events, min(poll, remaining))


def heartbeat_notify_payload(tenant_id: uuid.UUID, device_id: uuid.UUID) -> str:
    return f"{tenant_id}|{device_id}"


def parse_heartbeat_notify(payload: object) -> tuple[uuid.UUID, uuid.UUID] | None:
    if not isinstance(payload, str):
        return None
    tenant_text, sep, device_text = payload.partition("|")
    if not sep:
        return None
    try:
        return uuid.UUID(tenant_text), uuid.UUID(device_text)
    except ValueError:
        return None


_NOTIFY_CONN: Any = None
_NOTIFY_LOCK: asyncio.Lock | None = None


async def notify_device_heartbeat(
    database_url: str, tenant_id: uuid.UUID, device_id: uuid.UUID
) -> None:
    """``pg_notify`` the device id. This does not insert a durable event row."""

    global _NOTIFY_CONN, _NOTIFY_LOCK
    import asyncpg

    from controlplane_events.store import asyncpg_dsn

    if _NOTIFY_LOCK is None:
        _NOTIFY_LOCK = asyncio.Lock()
    payload = heartbeat_notify_payload(tenant_id, device_id)
    async with _NOTIFY_LOCK:
        closed = _NOTIFY_CONN is None or bool(getattr(_NOTIFY_CONN, "is_closed", lambda: True)())
        if closed:
            _NOTIFY_CONN = await asyncpg.connect(asyncpg_dsn(database_url), timeout=_NOTIFY_TIMEOUT_S)
        try:
            await _NOTIFY_CONN.execute(
                "SELECT pg_notify($1, $2)",
                HEARTBEAT_CHANNEL,
                payload,
                timeout=_NOTIFY_TIMEOUT_S,
            )
        except Exception:
            conn = _NOTIFY_CONN
            _NOTIFY_CONN = None
            if conn is not None:
                try:
                    await conn.close()
                except Exception:
                    pass
            raise


async def close_heartbeat_notifications() -> None:
    global _NOTIFY_CONN, _NOTIFY_LOCK
    if _NOTIFY_LOCK is None:
        return
    async with _NOTIFY_LOCK:
        connection, _NOTIFY_CONN = _NOTIFY_CONN, None
        if connection is not None:
            try:
                await connection.close()
            except Exception:
                logger.debug("heartbeat NOTIFY close failed", exc_info=True)
    _NOTIFY_LOCK = None


async def listen_for_heartbeats(database_url: str, stop: asyncio.Event) -> None:
    """Wake one host's waiters on ``hypermesh_device_heartbeat``."""

    try:
        import asyncpg
    except ImportError:
        logger.info("asyncpg missing; heartbeat grace will poll only")
        return

    from controlplane_events.store import asyncpg_dsn

    delay = 1.0
    while not stop.is_set():
        conn = None
        try:
            conn = await asyncpg.connect(asyncpg_dsn(database_url), timeout=_NOTIFY_TIMEOUT_S)
            delay = 1.0
            loop = asyncio.get_running_loop()

            def _on_notify(
                _connection: object, _pid: object, _channel: object, payload: object
            ) -> None:
                parsed = parse_heartbeat_notify(payload)
                if parsed is None:
                    return
                tenant_id, device_id = parsed
                loop.call_soon_threadsafe(note_heartbeat, tenant_id, device_id)

            await conn.add_listener(HEARTBEAT_CHANNEL, _on_notify)
            while not stop.is_set():
                if getattr(conn, "is_closed", lambda: False)():
                    break
                await asyncio.sleep(min(grace_poll_s(), 1.0))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "LISTEN %s dropped; retry in %.0fs",
                HEARTBEAT_CHANNEL,
                delay,
                exc_info=True,
            )
        finally:
            if conn is not None:
                try:
                    await conn.close()
                except Exception:
                    logger.debug("heartbeat LISTEN close failed", exc_info=True)
        if stop.is_set():
            return
        try:
            await asyncio.wait_for(stop.wait(), timeout=delay)
        except TimeoutError:
            pass
        delay = min(delay * 2, 30.0)
