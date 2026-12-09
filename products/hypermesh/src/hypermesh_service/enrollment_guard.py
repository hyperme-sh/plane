"""Refuse to serve Hypermesh traffic from a database that looks wiped.

A Postgres container recreated on an empty data directory comes up as a valid,
empty database. Migrations then build a fresh schema and the service answers
as if no host had ever enrolled, so hosts lose their enrollment. This module
checks the database at startup and blocks every route except health, version
and metrics when the database looks freshly initialized or has lost hosts.

Signals:

* missing or mismatched current owner schema identity;
* zero enrolled hosts while the marker file says hosts existed.

The marker records the enrolled host count. Enrollment raises it; only an
authenticated de-enrollment lowers it, so a planned retirement of the last
host does not look like data loss.

The marker lives outside Postgres (``HYPERMESH_ENROLLMENT_MARKER_PATH``) so a
wiped database cannot wipe it too. ``HYPERMESH_ALLOW_EMPTY_DATABASE=1`` is the
explicit bootstrap switch for a brand-new deployment. That start records the
current enrolled-host count as the marker, replacing a higher or unreadable
marker left from an earlier database.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import tempfile
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from prometheus_client import Counter, Gauge

logger = logging.getLogger(__name__)

VERSION_TABLE = "alembic_version_hypermesh"
LEGACY_VERSION_TABLE = "alembic_version"
MARKER_ENV = "HYPERMESH_ENROLLMENT_MARKER_PATH"
ALLOW_EMPTY_ENV = "HYPERMESH_ALLOW_EMPTY_DATABASE"
ALLOWED_PREFIXES = ("/health", "/api/v1/health", "/version", "/metrics")

GUARD_BLOCKED = Gauge(
    "hypermesh_database_guard_blocked",
    "1 when the service refuses traffic because the database looks wiped or empty.",
)
ENROLLED_HOSTS = Gauge(
    "hypermesh_enrolled_hosts",
    "Enrolled, non-archived hosts seen by this process.",
)
ENROLLED_HOSTS_HIGH_WATER = Gauge(
    "hypermesh_enrolled_hosts_high_water",
    "Enrolled host count recorded in the marker file.",
)
MARKER_WRITE_FAILURES = Counter(
    "hypermesh_enrollment_marker_write_failures_total",
    "Times the enrollment marker could not be updated after an enrollment change.",
)


@dataclass(frozen=True)
class GuardResult:
    blocked: bool
    reason: str | None
    enrolled_hosts: int
    high_water: int


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes"}


def allow_empty_database() -> bool:
    return _truthy(os.environ.get(ALLOW_EMPTY_ENV))


def marker_path() -> Path | None:
    raw = (os.environ.get(MARKER_ENV) or "").strip()
    return Path(raw) if raw else None


def read_high_water(path: Path | None) -> int:
    if path is None or not path.exists():
        return 0
    try:
        return max(0, int(json.loads(path.read_text())["max_enrolled_hosts"]))
    except (ValueError, KeyError, TypeError, OSError) as exc:
        # An unreadable marker is not proof the database is fine.
        raise RuntimeError(f"enrollment marker {path} is unreadable: {exc}") from exc


@contextmanager
def _marker_lock(path: Path):
    """Exclusive lock shared by every replica that mounts the marker directory."""

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.parent / (path.name + ".lock"), "a") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _write_marker(path: Path, enrolled_hosts: int) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".marker-")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump({"max_enrolled_hosts": enrolled_hosts}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        # Do not leave temporary files behind; retries would pile them up.
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    # Make the rename itself durable, so a crash cannot bring back the old count.
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _record_locked(
    path: Path,
    count: Callable[[], int],
    *,
    allow_lower: bool,
    replace_unreadable: bool,
) -> int:
    """Body of ``record_high_water``. The caller holds the marker lock."""

    unreadable = False
    try:
        current = read_high_water(path)
    except RuntimeError:
        if not replace_unreadable:
            raise
        unreadable = True
        current = 0
    value = count()
    if (
        not unreadable
        and path.exists()
        and (value == current or (value < current and not allow_lower))
    ):
        ENROLLED_HOSTS_HIGH_WATER.set(current)
        return current
    # A missing or replaced marker is always written, which also proves it is writable.
    target = value if (unreadable or allow_lower or value > current) else current
    _write_marker(path, target)
    ENROLLED_HOSTS_HIGH_WATER.set(target)
    return target


def record_high_water(
    path: Path | None,
    enrolled_hosts: int | Callable[[], int],
    *,
    allow_lower: bool = False,
    replace_unreadable: bool = False,
) -> int:
    """Raise the marker to the enrolled count. Lowers it only with ``allow_lower``.

    ``enrolled_hosts`` may be a callable so the count is taken while holding the
    lock, which serializes concurrent enrollments and de-enrollments.
    ``replace_unreadable`` writes over a marker that cannot be parsed. Pass an
    int, not a callable, when the count was already taken.
    """

    count = enrolled_hosts if callable(enrolled_hosts) else (lambda: enrolled_hosts)
    if path is None:
        return count()
    with _marker_lock(path):
        return _record_locked(
            path, count, allow_lower=allow_lower, replace_unreadable=replace_unreadable
        )


def evaluate(*, version_present: bool, enrolled_hosts: int, high_water: int, allow_empty: bool) -> GuardResult:
    reason = None
    if not version_present:
        reason = "no migration version row; the database looks freshly initialized"
    elif enrolled_hosts == 0 and high_water > 0:
        reason = f"0 enrolled hosts but the marker records {high_water}; the database looks wiped"
    blocked = reason is not None and not allow_empty
    return GuardResult(blocked=blocked, reason=reason, enrolled_hosts=enrolled_hosts, high_water=high_water)


def sql_version_present(session_factory: Any) -> bool:
    from sqlalchemy import inspect, text

    with session_factory() as session:
        conn = session.connection()
        inspector = inspect(conn)
        schema = conn.execute(text('SELECT current_schema()')).scalar_one()
        if inspector.has_table('owner_schema_version', schema=schema):
            from hypermesh_service.owner_version import expected_digest, version_matches
            versions = conn.execute(text('SELECT revision,sha256 FROM owner_schema_version')).all()
            return version_matches(versions, expected_digest())

        return False


def count_enrolled(store: Any, tenant_ids: Any) -> int:
    total = 0
    for tenant_id in tenant_ids:
        for device in store.devices_for(tenant_id).values():
            if getattr(device, "enrolled", False) and getattr(device, "archived_at", None) is None:
                total += 1
    return total


def _evaluate_snapshot(
    path: Path | None,
    factory: Any,
    count: Callable[[], int],
    allow_empty: bool,
) -> GuardResult:
    """Count, read the marker, decide, and record. Caller holds the marker lock.

    Taking the count and the marker under the same lock as enrollment and
    de-enrollment updates gives a consistent snapshot: a concurrent
    de-enrollment cannot commit its lower count between the two reads.
    """

    enrolled = count()
    try:
        high_water = read_high_water(path)
    except RuntimeError as exc:
        result = GuardResult(not allow_empty, str(exc), enrolled, 0)
    else:
        # Export the stored marker before any block, so a wipe alert sees it.
        ENROLLED_HOSTS_HIGH_WATER.set(high_water)
        result = evaluate(
            version_present=sql_version_present(factory),
            enrolled_hosts=enrolled,
            high_water=high_water,
            allow_empty=allow_empty,
        )
    ENROLLED_HOSTS.set(enrolled)
    if result.blocked or path is None:
        return result
    if result.reason:
        logger.warning("database guard overridden by %s: %s", ALLOW_EMPTY_ENV, result.reason)
    try:
        # Bootstrap is a new baseline. Keep the current count, not a marker
        # left behind by an earlier database.
        written = _record_locked(
            path,
            lambda: enrolled,
            allow_lower=allow_empty,
            replace_unreadable=allow_empty,
        )
    except (OSError, RuntimeError) as exc:
        # Without a writable marker a later wipe would go unnoticed.
        logger.critical("DATABASE GUARD: cannot write the enrollment marker %s: %s", path, exc)
        return GuardResult(not allow_empty, f"enrollment marker not writable: {exc}", enrolled, result.high_water)
    return GuardResult(False, result.reason, enrolled, written)


def check_at_startup(persist: Any, store: Any, *, isolated: bool = False) -> GuardResult:
    """Run the guard for a SQL-backed store. Memory sessions are never blocked.

    Also used by ``recheck_periodically`` to detect loss and recovery at runtime.
    """

    factory = getattr(persist, "session_factory", None)
    tenants = getattr(persist, "known_tenant_ids", None)
    if factory is None or tenants is None:
        GUARD_BLOCKED.set(0)
        return GuardResult(False, None, 0, 0)
    path = marker_path()
    allow_empty = allow_empty_database()

    def count() -> int:
        if isolated:
            return _sql_enrolled_aggregate(factory, persist, None)
        return count_enrolled(store, list(tenants()))

    if path is None:
        result = _evaluate_snapshot(None, factory, count, allow_empty)
    else:
        try:
            with _marker_lock(path):
                result = _evaluate_snapshot(path, factory, count, allow_empty)
        except OSError as exc:
            # The marker directory cannot be created or locked.
            logger.critical("DATABASE GUARD: cannot lock the enrollment marker %s: %s", path, exc)
            enrolled = count()
            ENROLLED_HOSTS.set(enrolled)
            result = GuardResult(not allow_empty, f"enrollment marker not writable: {exc}", enrolled, 0)
    GUARD_BLOCKED.set(1 if result.blocked else 0)
    if result.blocked:
        logger.critical(
            "DATABASE GUARD: refusing enrollment and Hypermesh traffic: %s. "
            "Restore the data directory or a backup. Set %s=1 only for a brand-new deployment.",
            result.reason,
            ALLOW_EMPTY_ENV,
        )
    return result


RECHECK_ENV = "HYPERMESH_GUARD_RECHECK_S"
DEFAULT_RECHECK_S = 30.0


def recheck_interval_s() -> float:
    try:
        value = float(os.environ.get(RECHECK_ENV) or DEFAULT_RECHECK_S)
    except ValueError:
        return DEFAULT_RECHECK_S
    return value if value > 0 else DEFAULT_RECHECK_S


async def recheck_periodically(
    state: Any,
    persist: Any,
    store: Any,
    stop: Any,
    *,
    interval_s: float | None = None,
) -> None:
    """Check every replica until shutdown, including after recovery.

    The same marker lock protects each snapshot and deliberate marker updates.
    A healthy process must detect a later database wipe without restarting.
    """

    import asyncio

    interval = interval_s if interval_s is not None else recheck_interval_s()
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
            return
        except TimeoutError:
            pass
        try:
            result = await asyncio.to_thread(check_at_startup, persist, store, isolated=True)
        except Exception:
            logger.exception("database guard re-check failed; keeping previous guard state")
            continue
        was_blocked = getattr(getattr(state, "database_guard", None), "blocked", False)
        state.database_guard = result
        if was_blocked and not result.blocked:
            logger.warning("database guard re-check passed; serving traffic again")


class MarkerUpdateFailed(RuntimeError):
    """The marker could not be lowered after a committed de-enrollment."""


def note_enrollment(store: Any, tenant_id: Any = None) -> None:
    """Raise the marker after a committed enrollment.

    One aggregate COUNT under the marker lock; device rows are not loaded and
    tenants are not scanned row by row. No marker path means no count. The
    marker is written only when the count is above it.
    """

    path = marker_path()
    if path is None:
        return
    try:
        record_high_water(path, lambda: _enrolled_aggregate(store, tenant_id))
    except Exception:
        # The enrollment is committed. A marker that stays lower than the
        # real count fails open, so do not fail the request.
        MARKER_WRITE_FAILURES.inc()
        logger.exception("could not update the enrollment marker")


def note_known_count(enrolled_hosts: int) -> None:
    """Raise the marker from a count that was already taken.

    Does not list tenants or load devices. A lower count leaves a higher
    marker in place.
    """

    try:
        record_high_water(marker_path(), max(0, int(enrolled_hosts)))
    except Exception:
        # The enrollment change is already committed; do not fail the request.
        MARKER_WRITE_FAILURES.inc()
        logger.exception("could not update the enrollment marker")


def _marker_tenant_ids(persist: Any, tenant_id: Any) -> set[Any]:
    known = getattr(persist, "known_tenant_ids", None)
    tenant_ids = set(known()) if known is not None else set()
    if tenant_id is not None:
        tenant_ids.add(tenant_id)
    return tenant_ids


def _enrolled_count_statement(tenant_id: Any = None):
    from sqlalchemy import func, select

    from hypermesh_service.models import HypermeshDevice

    filters = (
        HypermeshDevice.enrolled.is_(True),
        HypermeshDevice.archived_at.is_(None),
    )
    if tenant_id is not None:
        filters = (HypermeshDevice.tenant_id == tenant_id, *filters)
    return select(func.count()).select_from(HypermeshDevice).where(*filters)


def _sql_enrolled_aggregate(session_factory: Any, persist: Any, tenant_id: Any) -> int:
    """One COUNT of enrolled hosts. Does not load device rows.

    A role that bypasses row security can count every tenant in that single
    statement. Otherwise each tenant is one COUNT under its own tenant id,
    because forced row security hides other tenants' rows.
    """

    from sqlalchemy import text

    with session_factory() as session:
        sees_all = bool(session.execute(text(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
        )).scalar_one())
        if sees_all:
            return int(session.scalar(_enrolled_count_statement()) or 0)
    total = 0
    for tid in _marker_tenant_ids(persist, tenant_id):
        with session_factory() as session:
            session.execute(
                text("SELECT set_config('app.current_tenant_id', :tid, true)"),
                {"tid": str(tid)},
            )
            total += int(session.scalar(_enrolled_count_statement(tid)) or 0)
    return total


def _enrolled_aggregate(store: Any, tenant_id: Any) -> int:
    persist = getattr(store, "_persist", None)
    factory = getattr(persist, "session_factory", None)
    if factory is not None:
        enrolled = _sql_enrolled_aggregate(factory, persist, tenant_id)
    else:
        enrolled = count_enrolled(store, _marker_tenant_ids(persist, tenant_id))
    ENROLLED_HOSTS.set(enrolled)
    return enrolled


def note_deenrollment(store: Any, tenant_id: Any = None) -> None:
    """Record a deliberate de-enrollment, which may lower the marker.

    The count is taken while holding the marker lock. It is one aggregate,
    not a load of every tenant's devices. No marker path means no count.

    Raises ``MarkerUpdateFailed`` when the marker cannot be updated. A marker
    left above the real count would block the next startup, so the caller
    must report the failure and let a retry repair it.
    """

    path = marker_path()
    if path is None:
        return
    try:
        # A de-enrollment is authenticated, so an unreadable marker is
        # replaced with the current count rather than left to block startup.
        record_high_water(
            path,
            lambda: _enrolled_aggregate(store, tenant_id),
            allow_lower=True,
            replace_unreadable=True,
        )
    except Exception as exc:
        MARKER_WRITE_FAILURES.inc()
        logger.exception("could not lower the enrollment marker")
        raise MarkerUpdateFailed(str(exc)) from exc


def repair_after_deenrollment(store: Any, tenant_id: Any = None) -> None:
    """Re-run the lowering on a retry of an already-retired host.

    Repairs a marker left high or unreadable by an earlier failure. Skipped
    when there is no marker path or the marker reads 0, so a retry costs at
    most one file read and one aggregate COUNT. The marker is only rewritten
    when the count is below it or the marker is unreadable. A failure raises
    ``MarkerUpdateFailed`` so the retry keeps reporting 503.
    """

    path = marker_path()
    if path is None:
        return
    try:
        if read_high_water(path) == 0:
            return
    except RuntimeError:
        pass  # Unreadable: replace it below.
    note_deenrollment(store, tenant_id)


class DatabaseGuardMiddleware:
    """ASGI middleware that answers 503 while the guard is blocked."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            state = getattr(scope.get("app"), "state", None)
            result = getattr(state, "database_guard", None) if state is not None else None
            path = scope.get("path", "")
            repair = scope.get("method") == "POST" and re.fullmatch(
                r"/api/v1/hypermesh/devices/[0-9a-fA-F-]{36}/deenroll", path
            )
            # This handler retains tenant/owner authentication and permits only
            # marker repair for an already-retired persisted host while blocked.
            if result is not None and result.blocked and not repair and not path.startswith(ALLOWED_PREFIXES):
                body = json.dumps({"detail": "Service unavailable: database failed the startup durability check"}).encode()
                await send({
                    "type": "http.response.start",
                    "status": 503,
                    "headers": [(b"content-type", b"application/json"), (b"retry-after", b"60")],
                })
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


async def wait_for_guard(blocked: Callable[[], bool] | None, stop: Any = None) -> bool:
    """Pause background work without writing or claiming messages; stop promptly."""
    import asyncio

    while blocked is not None and blocked():
        if stop is None:
            await asyncio.sleep(0.1)
        else:
            if stop.is_set():
                return False
            try:
                await asyncio.wait_for(stop.wait(), timeout=0.1)
                return False
            except TimeoutError:
                pass
    return stop is None or not stop.is_set()
