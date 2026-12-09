"""Skip a lab_pull that would fill the host disk.

The agent pull channel is the dispatch. The soak queue uses the same
numbers and does not offer a pull the last report cannot hold. Free
bytes are ``health.disk_free_bytes`` on the device health row, reloaded
from persist so a restart or another replica cannot dispatch on a stale
in-memory value. When ``health.model_cache_evictable_bytes`` is also
present, that cache can be added to the free space. A host that does not
send the cache field contributes no evictable bytes. A host may send it
only when it evicts least-recently-used models before the pull, on the
same filesystem as the free-space value, and never counting the loaded
or leased model. That host behavior is hypermesh-host's LRU pull
request. The weight size comes from the catalog row written by app
intake. Neither number is read from infra config. An absent
``disk_free_bytes`` or an unknown catalog size fails closed: dispatch
does not hand the pull out, and cert jobs for that same catalog stay
pending with it. The skip reason is stored on each held job.
"""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from hypermesh_service.domain.models import CERT_JOB_KINDS, CertJob, Device, JobKind, JobStatus
from hypermesh_service.store import HypermeshStore

logger = logging.getLogger(__name__)

GIB = 1024**3
DISK_SAFETY_BYTES = 2 * GIB
_SKIP_MAX = 256


@dataclass(frozen=True, slots=True)
class LabPullHoldEvent:
    """One disk-gate hold. ``count`` includes the pull and same-catalog certs.

    ``reason`` is the lab_pull skip text. Not a secret.
    """

    tenant_id: uuid.UUID
    device_id: uuid.UUID
    catalog_id: str
    reason: str
    count: int


LabPullHoldHook = Callable[[LabPullHoldEvent], None]
_hold_hooks: list[LabPullHoldHook] = []


def register_lab_pull_hold_hook(hook: LabPullHoldHook) -> Callable[[], None]:
    """Register a callback for a newly recorded disk-gate hold.

    The upcoming /metrics pull request can register a counter or gauge here.
    The returned function removes the hook. A hook error is logged and does
    not change dispatch.
    """

    _hold_hooks.append(hook)

    def unregister() -> None:
        try:
            _hold_hooks.remove(hook)
        except ValueError:
            return

    return unregister


def lab_pull_bytes_required(model_size_bytes: int) -> int:
    """Model size plus 10 percent, plus 2 GiB."""

    margin = (model_size_bytes + 9) // 10
    return model_size_bytes + margin + DISK_SAFETY_BYTES


def available_disk_bytes(
    disk_free_bytes: int | None,
    model_cache_evictable_bytes: int | None,
) -> int | None:
    """Free space plus evictable cache when both are present.

    ``disk_free_bytes`` alone is the available space when the cache field
    is absent. An absent free-space field stays absent. The cache value
    counts only when the host evicts least-recently-used models before the
    pull, on this same filesystem, excluding the loaded or leased model.
    """

    if disk_free_bytes is None:
        return None
    if model_cache_evictable_bytes is None:
        return disk_free_bytes
    return disk_free_bytes + model_cache_evictable_bytes


def lab_pull_skip_reason(
    *,
    disk_free_bytes: int | None,
    model_size_bytes: int | None,
    model_cache_evictable_bytes: int | None = None,
) -> str | None:
    """None when the pull may be handed to the host."""

    available = available_disk_bytes(disk_free_bytes, model_cache_evictable_bytes)
    if available is None:
        return "lab_pull skipped: health.disk_free_bytes is absent"
    if model_size_bytes is None:
        return "lab_pull skipped: catalog model size is unknown"
    needed = lab_pull_bytes_required(model_size_bytes)
    if available < needed:
        if model_cache_evictable_bytes is None:
            space = f"host disk free space {disk_free_bytes} bytes"
        else:
            space = (
                f"host disk free space {disk_free_bytes} bytes "
                f"plus evictable cache {model_cache_evictable_bytes} bytes"
            )
        reason = (
            f"lab_pull skipped: {space} "
            f"is below model size {model_size_bytes} bytes plus 10% and 2 GiB "
            f"(need {needed} bytes)"
        )
        return reason[:_SKIP_MAX]
    return None


def reported_disk_space(store: HypermeshStore, device: Device) -> tuple[int | None, int | None]:
    """Last persisted ``disk_free_bytes`` and ``model_cache_evictable_bytes``.

    The in-memory health row is replaced from persist first. A restart, a
    re-queue on another replica, or a stale free-space figure in this
    process cannot count as room. No health row, or a health row that
    omitted a field, leaves that field absent. Absent free space is not
    room. An omitted evictable-cache field is not room either: only free
    bytes count.
    """

    store.reload_device_health(device.tenant_id)
    health = store.device_health_for(device.tenant_id).get(device.id)
    if health is None:
        return None, None
    return health.disk_free_bytes, health.model_cache_evictable_bytes


def pull_exceeds_reported_disk(
    store: HypermeshStore,
    device: Device,
    *,
    catalog_id: str | None,
    size_bytes: int | None,
) -> bool:
    """True when the last report is present and too small for this weight.

    Absent free space and an unknown catalog size are not this predicate.
    Dispatch fail-closes those. The soak queue uses this so it does not
    offer a pull the last report cannot hold. A missing evictable-cache
    field does not add bytes.
    """

    free, evictable = reported_disk_space(store, device)
    size = size_bytes
    if size is None:
        size = catalog_size_bytes(store, device.tenant_id, catalog_id)
    available = available_disk_bytes(free, evictable)
    if available is None or size is None:
        return False
    return available < lab_pull_bytes_required(size)


def catalog_size_bytes(
    store: HypermeshStore, tenant_id: uuid.UUID, catalog_id: str | None
) -> int | None:
    key = (catalog_id or "").strip()
    if not key:
        return None
    row = store.catalog_for(tenant_id).get(key)
    if row is None:
        return None
    return row.size_bytes


def held_pull_snapshot(
    store: HypermeshStore, tenant_id: uuid.UUID, device_id: uuid.UUID
) -> tuple[int, str | None]:
    """Pending jobs this device is holding, and the lab_pull skip reason."""

    pending = [
        job
        for job in store.jobs_for(tenant_id).values()
        if job.device_id == device_id
        and job.status is JobStatus.PENDING
        and (job.dispatch_skip_reason or "").strip()
    ]
    if not pending:
        return 0, None
    pulls = [job for job in pending if job.kind == JobKind.LAB_PULL]
    source = pulls or pending
    source.sort(key=lambda job: (job.created_at, str(job.id)))
    return len(pending), source[0].dispatch_skip_reason


def next_agent_job(store: HypermeshStore, device: Device, *, recertification_only: bool = False) -> CertJob | None:
    """Next job to hand the host. A lab_pull that does not fit stays pending.

    Lease and sell jobs stay ahead of cert jobs and are still handed out.
    While a lab_pull is held, cert jobs for that same catalog stay pending
    too, so the host does not soak weights the pull has not fetched.
    """

    tenant_id = device.tenant_id
    pending = [
        job
        for job in store.jobs_for(tenant_id).values()
        if job.device_id == device.id and job.status is JobStatus.PENDING
        and not (job.lab_binding or {}).get("fleet_plan_id")
        and not (job.kind is JobKind.LEASE_START and device.reboot_required)
        and (job.kind != JobKind.MODEL_EVICT or os.environ.get("HYPERMESH_MODEL_OPERATIONS_ENABLED") == "1")
    ]
    pending.sort(key=lambda job: job.created_at)
    other = [job for job in pending if job.kind not in CERT_JOB_KINDS]
    certs = [job for job in pending if job.kind in CERT_JOB_KINDS]
    if other and not recertification_only:
        return _clear_skip(store, tenant_id, other[0])

    if getattr(device, "observed_environment_hash", None) is not None:
        from hypermesh_service.recertification import occupied_for_certification
        if occupied_for_certification(store, device):
            return None

    free, evictable = reported_disk_space(store, device)
    held: dict[str, tuple[CertJob, str]] = {}
    newly_held = False
    for job in certs:
        if job.kind != JobKind.LAB_PULL:
            continue
        reason = lab_pull_skip_reason(
            disk_free_bytes=free,
            model_cache_evictable_bytes=evictable,
            model_size_bytes=catalog_size_bytes(store, tenant_id, job.catalog_id),
        )
        if reason is None:
            continue
        held.setdefault(_catalog_key(job), (job, reason))
        if _record_skip(store, tenant_id, job, reason):
            newly_held = True

    def dispatch(job: CertJob) -> CertJob:
        if newly_held and held:
            _emit_hold(store, device, held)
        return _clear_skip(store, tenant_id, job)

    for job in certs:
        key = _catalog_key(job)
        held_pull = held.get(key)
        if recertification_only and (
            job.kind not in {JobKind.PATH_B, JobKind.COMPACT_CERT}
            or job.tenant_id != tenant_id
            or not job.environment_hash
            or job.environment_hash != device.observed_environment_hash
        ):
            continue
        if job.kind == JobKind.LAB_PULL:
            if held_pull is not None:
                continue
            _release_catalog(store, tenant_id, certs, key, keep=job)
            return dispatch(job)
        if held_pull is not None:
            pull, reason = held_pull
            if _record_skip(store, tenant_id, job, _waiting_reason(pull, reason)):
                newly_held = True
            continue
        return dispatch(job)
    if newly_held and held:
        _emit_hold(store, device, held)
    return None


def _catalog_key(job: CertJob) -> str:
    return (job.catalog_id or "").strip()


def _waiting_reason(pull: CertJob, reason: str) -> str:
    return f"waiting on lab_pull {pull.id}: {reason}"[:_SKIP_MAX]


def _release_catalog(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    certs: list[CertJob],
    catalog_id: str,
    *,
    keep: CertJob,
) -> None:
    for job in certs:
        if job.id == keep.id or _catalog_key(job) != catalog_id:
            continue
        if job.dispatch_skip_reason:
            _clear_skip(store, tenant_id, job)


def _record_skip(
    store: HypermeshStore, tenant_id: uuid.UUID, job: CertJob, reason: str
) -> bool:
    if job.dispatch_skip_reason == reason:
        return False
    updated = job.model_copy(update={"dispatch_skip_reason": reason})
    store.jobs_for(tenant_id)[job.id] = updated
    logger.info(
        "lab_pull dispatch skipped job_id=%s device_id=%s catalog_id=%s reason=%s",
        job.id,
        job.device_id,
        job.catalog_id or "",
        reason,
    )
    return True


def _emit_hold(
    store: HypermeshStore,
    device: Device,
    held: dict[str, tuple[CertJob, str]],
) -> None:
    count, reason = held_pull_snapshot(store, device.tenant_id, device.id)
    pull, fallback = next(iter(held.values()))
    shown = reason or fallback
    catalog_id = pull.catalog_id or ""
    logger.info(
        "lab_pull disk gate holding device_id=%s catalog_id=%s held_count=%s reason=%s",
        device.id,
        catalog_id,
        count,
        shown,
    )
    event = LabPullHoldEvent(
        tenant_id=device.tenant_id,
        device_id=device.id,
        catalog_id=catalog_id,
        reason=shown,
        count=count,
    )
    for hook in tuple(_hold_hooks):
        try:
            hook(event)
        except Exception:
            logger.exception("lab_pull hold hook failed device_id=%s", device.id)


def _clear_skip(store: HypermeshStore, tenant_id: uuid.UUID, job: CertJob) -> CertJob:
    if not job.dispatch_skip_reason:
        return job
    updated = job.model_copy(update={"dispatch_skip_reason": None})
    store.jobs_for(tenant_id)[job.id] = updated
    return updated
