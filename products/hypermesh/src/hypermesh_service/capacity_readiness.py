"""On-demand TEST handoff check using the running Plane's capacity pool."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Lock

from fastapi import APIRouter, Request, Response
from sqlalchemy import text

from hypermesh_service import lab_heartbeat_windows
from hypermesh_service.maintenance_readiness import MAINTENANCE
from hypermesh_service.managed_lab_fixture import CLASSES, aliases
from hypermesh_service.startup_capacity import TENANT

router = APIRouter(include_in_schema=False)

SCOPE = text("""
    SELECT session_user = 'plane_capacity_test'
       AND current_user = session_user
       AND current_database() = 'host_capacity'
       AND NOT has_database_privilege(current_database(), 'CREATE')
       AND NOT has_schema_privilege('public', 'CREATE')
       AND NOT has_schema_privilege('host_capacity', 'CREATE')
       AND NOT has_any_column_privilege('host_capacity.participant', 'SELECT')
       AND NOT has_table_privilege('host_capacity.reservation', 'UPDATE')
       AND NOT pg_has_role('plane_capacity_production', 'MEMBER')
       AND NOT pg_has_role('plane_capacity_migration', 'MEMBER')
""")


# A stalled read must neither consume the normal request workers nor queue
# additional checkouts behind the one TEST connection.
_WORKER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lab-readiness")
_SLOT = Lock()
_TIMEOUT = 15


@dataclass
class Progress:
    stage: str = "inventory"


def outcome(capacity, *, maintenance=False, progress=None):
    progress = progress or Progress()
    if not capacity or not capacity.database_source or len(CLASSES) != 5 or set(aliases()) != set(CLASSES):
        return "scope"
    _, window, labs = lab_heartbeat_windows.sample()
    if set(labs) != set(CLASSES) or not 0 < window <= 180:
        return "scope"
    expected = {(TENANT, device) for device, _, status in labs.values() if status == "current"}
    if len(expected) != 5:
        return "scope"
    progress.stage = "checkout"
    with capacity.engine.begin() as db:
        progress.stage = "transaction"
        db.execute(text("SET TRANSACTION READ ONLY"))
        if db.scalar(SCOPE) is not True:
            return "scope"
        result = db.scalar(text(MAINTENANCE)) if maintenance else "ready"
        rows = db.execute(text("SELECT tenant_id, device_id FROM host_capacity.my_devices() LIMIT 6")).all()
    now = datetime.now(UTC)
    if (len(rows) != 5 or set(rows) != expected or
            not all(timedelta(0) <= now - seen <= timedelta(seconds=window) for _, seen, _ in labs.values())):
        return "scope"
    return result


def local_request(request):
    return (request.client is not None and request.client.host == "127.0.0.1"
            and request.headers.get("host") == "127.0.0.1:8000"
            and not any(key in request.headers for key in ("forwarded", "x-forwarded-for", "x-forwarded-host")))


@router.get("/hypermesh/internal/test/capacity-ready")
async def readiness(request: Request):
    return await _probe(request, maintenance=False)


@router.get("/hypermesh/internal/test/maintenance-ready")
async def maintenance_readiness(request: Request):
    return await _probe(request, maintenance=True)


def _read(capacity, maintenance, progress):
    try:
        return outcome(capacity, maintenance=maintenance, progress=progress)
    except Exception:
        # Do not propagate driver errors or inventory details to the event loop.
        return "unavailable"


async def _probe(request, *, maintenance):
    if not local_request(request):
        return Response(status_code=404)
    headers = {"Cache-Control": "no-store"}
    result = "unavailable"
    progress = Progress()
    if not _SLOT.acquire(blocking=False):
        headers["X-Test-Probe"] = "busy"
    else:
        try:
            future = _WORKER.submit(_read, request.app.state.hm_store.shared_capacity, maintenance, progress)
        except Exception:
            _SLOT.release()
            headers["X-Test-Probe"] = "dispatch"
        else:
            # A client disconnect or deadline does not cancel a running SQL call.
            future.add_done_callback(lambda _: _SLOT.release())
            pending = asyncio.wrap_future(future)
            done, _ = await asyncio.wait([pending], timeout=_TIMEOUT)
            if done:
                result = pending.result()
                if result == "unavailable":
                    headers["X-Test-Probe"] = "failed-" + progress.stage
            else:
                headers["X-Test-Probe"] = "timeout-" + progress.stage
    if maintenance:
        headers["X-Test-Maintenance"] = (
            result if result in ("ready", "missing", "incompatible", "denied", "scope") else "unavailable"
        )
    return Response(status_code=204 if result == "ready" else 503, headers=headers)


@router.post("/hypermesh/internal/test/qualify-gateway")
async def qualify_gateway(request: Request):
    from hypermesh_service import startup_delegation
    from hypermesh_service.internal_auth import require_internal_settle
    from hypermesh_service.lease_reconciliation import refresh_participants

    if not local_request(request) or not startup_delegation.enabled():
        return Response(status_code=404)
    require_internal_settle(request)
    store = request.app.state.hm_store
    try:
        if not store.shared_capacity or not await refresh_participants(store):
            return Response(status_code=503)
        accepted = await startup_delegation.reconcile(store, on_demand=True)
    except Exception:
        return Response(status_code=503)
    return Response(status_code=202 if accepted else 409)
