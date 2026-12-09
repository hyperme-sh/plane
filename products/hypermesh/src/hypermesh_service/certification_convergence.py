"""Automatic host certification convergence without operator actions.

Heartbeats and fleet health drive stale job reaping,
bounded renewal backoff, sell posture recovery, and a fixed vocabulary for
why a host is not placement-green.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from hypermesh_service.domain.models import (
    owner_closure_pending,
    CERT_JOB_KINDS,
    CertifiedRuntimeResult,
    CertificationProgress,
    JobKind,
    JobStatus,
    PathBState,
    PlaneRole,
    offers_model_lease,
)
from hypermesh_service.lab_reports import SUSTAINED_PROTOCOLS

_CONVERGENCE_CERT_KINDS = frozenset({JobKind.PATH_B, JobKind.COMPACT_CERT})
from hypermesh_service.recertification import certification_current, occupied_for_certification

CERT_JOB_PENDING_MAX_AGE = timedelta(hours=2)
RETRY_BASE = timedelta(minutes=5)
RETRY_CEILING = timedelta(hours=1)


class CertificationBlockCategory(StrEnum):
    CERTIFIED = "certified"
    UNCERTIFIED_IDLE = "uncertified_idle"
    UNCERTIFIED_PENDING = "uncertified_pending"
    UNCERTIFIED_RETRY_WAIT = "uncertified_retry_wait"
    SUSPENDED_MEASUREMENT = "suspended_measurement"
    STALE_CERTIFICATE = "stale_certificate"
    INVENTORY_DRIFT = "inventory_drift"
    OWNER_CLOSURE_DRAINING = "owner_closure_draining"
    HOST_OCCUPIED = "host_occupied"
    INTAKE_BLOCKED = "intake_blocked"
    CLASS_UNQUALIFIED = "class_unqualified"
    CORE_SUITE_UNAVAILABLE = "core_suite_unavailable"
    SUPERVISOR_POSTURE = "supervisor_posture"
    MISSING_INVENTORY = "missing_inventory"
    ARCHIVED = "archived"
    NOT_ENROLLED = "not_enrolled"


def _cert_jobs_for_device(jobs, device_id: uuid.UUID):
    return [
        job
        for job in jobs.values()
        if job.device_id == device_id and job.kind in _CONVERGENCE_CERT_KINDS
        and not (job.lab_binding or {}).get("fleet_plan_id")
    ]


NON_MEASUREMENT_REASONS = frozenset({
    "Software changed before certification completed",
    "Certification assignment timed out",
    "Fleet benchmark assignment timed out",
    "certification cancelled: scheduling hold cleared",
    "Certification inputs changed before completion",
    "Certification result outside assigned environment",
    "Certification result missing required image hash",
})


def _recent_failures(jobs, device, *, now: datetime):
    out = []
    for job in _cert_jobs_for_device(jobs, device.id):
        if job.status is not JobStatus.FAILED or job.completed_at is None:
            continue
        if (job.dispatch_skip_reason or "") in NON_MEASUREMENT_REASONS:
            continue
        if job.environment_hash != device.observed_environment_hash:
            continue
        if device.environment_changed_at is not None and job.created_at < device.environment_changed_at:
            continue
        out.append(job)
    out.sort(key=lambda row: row.completed_at or now)
    return out


def retry_backoff_until(device, jobs, *, now: datetime) -> datetime | None:
    """Earliest time a new certification job may be queued after failures."""

    failures = _recent_failures(jobs, device, now=now)
    if not failures:
        if device.path_b_state is PathBState.SUSPENDED and device.last_path_b_at is not None:
            if device.environment_changed_at is None or device.environment_changed_at <= device.last_path_b_at:
                return device.last_path_b_at + RETRY_CEILING
        return None
    count = len(failures)
    delay = min(RETRY_CEILING, RETRY_BASE * (2 ** min(count - 1, 6)))
    return failures[-1].completed_at + delay


def retry_backoff_ready(device, jobs, *, now: datetime) -> bool:
    gate = retry_backoff_until(device, jobs, now=now)
    return gate is None or now >= gate


def renewal_job_identity(
    device,
    *,
    kind: JobKind,
    now: datetime,
    retry_generation: int,
) -> uuid.UUID:
    epoch = device.last_path_b_at.isoformat() if device.last_path_b_at else "initial"
    env_epoch = (
        device.environment_changed_at.isoformat()
        if device.environment_changed_at is not None
        else "none"
    )
    material = (
        f"recert-v2:{device.tenant_id}:{device.observed_environment_hash}:"
        f"{env_epoch}:{epoch}:{kind.value}:{retry_generation}"
    )
    return uuid.uuid5(device.id, material)


def _retired_assignments(jobs, device, *, now: datetime):
    retired_reasons = {
        "Software changed before certification completed",
        "Certification assignment timed out",
        "certification cancelled: scheduling hold cleared",
    }
    out = []
    for job in _cert_jobs_for_device(jobs, device.id):
        if job.status is not JobStatus.FAILED or job.completed_at is None:
            continue
        if (job.dispatch_skip_reason or "") not in retired_reasons:
            continue
        if job.environment_hash != device.observed_environment_hash:
            continue
        if device.environment_changed_at is not None and job.created_at < device.environment_changed_at:
            continue
        out.append(job)
    out.sort(key=lambda row: row.completed_at or now)
    return out


def retry_generation_for_device(device, jobs, *, now: datetime) -> int:
    failures = _recent_failures(jobs, device, now=now)
    retired = _retired_assignments(jobs, device, now=now)
    count = len(failures) + len(retired)
    if count:
        return count
    if device.path_b_state is PathBState.SUSPENDED and device.last_path_b_at is not None:
        return 1
    return 0


def reap_stuck_cert_jobs(store, device, *, now: datetime) -> int:
    """Fail pending certification assignments that exceeded the pending window."""

    jobs = store.jobs_for(device.tenant_id)
    reaped = 0
    for job in list(jobs.values()):
        if job.device_id != device.id or job.kind not in CERT_JOB_KINDS:
            continue
        if job.status is not JobStatus.PENDING:
            continue
        age = now - job.created_at
        if age < CERT_JOB_PENDING_MAX_AGE:
            continue
        updated = job.model_copy(
            update={
                "status": JobStatus.FAILED,
                "completed_at": now,
                "dispatch_skip_reason": "Certification assignment timed out",
            }
        )
        jobs[job.id] = updated
        reaped += 1
    return reaped


def prepare_device_cert_convergence(store, device, *, now: datetime | None = None) -> None:
    """Reap stale certification assignments."""

    now = now or datetime.now(UTC)
    device = store.devices_for(device.tenant_id).get(device.id, device)
    reap_stuck_cert_jobs(store, device, now=now)


def class_certification_supported(class_id: str | None) -> bool:
    from hypermesh_service.experimental_classes import DARWIN_LAB_CLASS_ID

    from hypermesh_service.certification_shape import BRONZE_GENERIC_CLASS

    key = (class_id or "").strip()
    if not key or key in {DARWIN_LAB_CLASS_ID, BRONZE_GENERIC_CLASS}:
        return False
    from hypermesh_service.strix_vulkan import VULKAN_HARDWARE_CLASSES

    if key in VULKAN_HARDWARE_CLASSES:
        return False
    return True


def certification_block_category(store, device, *, now: datetime | None = None) -> CertificationBlockCategory:
    now = now or datetime.now(UTC)
    if device.archived_at is not None:
        return CertificationBlockCategory.ARCHIVED
    if not device.enrolled:
        return CertificationBlockCategory.NOT_ENROLLED
    if owner_closure_pending(device):
        return CertificationBlockCategory.OWNER_CLOSURE_DRAINING
    if device.role is not PlaneRole.HOST or not offers_model_lease(device.host_type):
        return CertificationBlockCategory.SUPERVISOR_POSTURE
    if device.path_a.intake_result != "accepted":
        return CertificationBlockCategory.INTAKE_BLOCKED
    if device.observed_environment_hash is None:
        return CertificationBlockCategory.MISSING_INVENTORY
    if certification_current(device, now=now):
        return CertificationBlockCategory.CERTIFIED
    if not class_certification_supported(device.class_id):
        return CertificationBlockCategory.CLASS_UNQUALIFIED
    if occupied_for_certification(store, device):
        return CertificationBlockCategory.HOST_OCCUPIED
    if (
        device.certified_environment_hash
        and device.certified_environment_hash != device.observed_environment_hash
    ):
        return CertificationBlockCategory.INVENTORY_DRIFT
    if device.environment_changed_at is not None and (
        device.last_path_b_at is None
        or device.environment_changed_at > device.last_path_b_at
    ):
        return CertificationBlockCategory.INVENTORY_DRIFT
    jobs = store.jobs_for(device.tenant_id)
    pending = [
        job
        for job in _cert_jobs_for_device(jobs, device.id)
        if job.status is JobStatus.PENDING
        and job.environment_hash == device.observed_environment_hash
    ]
    if pending:
        return CertificationBlockCategory.UNCERTIFIED_PENDING
    if device.path_b_state is PathBState.SUSPENDED:
        if retry_backoff_ready(device, jobs, now=now):
            return CertificationBlockCategory.UNCERTIFIED_IDLE
        return CertificationBlockCategory.SUSPENDED_MEASUREMENT
    if not retry_backoff_ready(device, jobs, now=now):
        return CertificationBlockCategory.UNCERTIFIED_RETRY_WAIT
    return CertificationBlockCategory.UNCERTIFIED_IDLE

def current_runtime_result(device, device_jobs) -> CertifiedRuntimeResult | None:
    if device.observed_environment_hash is None:
        return None
    latest = max((
        job for job in device_jobs
        if job.suite_id in SUSTAINED_PROTOCOLS
        and job.environment_hash == device.observed_environment_hash
        and (device.environment_changed_at is None or job.created_at >= device.environment_changed_at)
        and job.status in {JobStatus.PASSED, JobStatus.FAILED}
        and job.completed_at is not None
        and job.result_effects_completed_at is not None
    ), key=lambda job: (job.completed_at, job.id), default=None)
    if latest is None:
        return None
    result = (latest.certification_evidence or {}).get("result") or {}
    if not result.get("runtime_image_id"):
        return None
    return CertifiedRuntimeResult(
        job_id=latest.id, verdict=latest.status.value, completed_at=latest.completed_at,
        runtime_image_id=result["runtime_image_id"], runtime_manifest_digest=result.get("runtime_manifest_digest"),
        jetson_l4t_release=result.get("jetson_l4t_release"),
    )


def certification_progress(
    store, device, category: CertificationBlockCategory, *, now: datetime,
) -> CertificationProgress:
    """Project the next action while retaining the last recorded verdict."""
    jobs = store.jobs_for(device.tenant_id)
    device_jobs = _cert_jobs_for_device(jobs, device.id)
    prior_verdict = None
    if device.last_path_b_at is not None:
        if device.path_b_state is PathBState.GREEN:
            prior_verdict = "passed"
        elif device.path_b_state is PathBState.SUSPENDED:
            prior_verdict = "failed"
        else:
            # A shape change can reset the projection without erasing its last result.
            for job in device_jobs:
                if job.completed_at == device.last_path_b_at and job.status in {JobStatus.PASSED, JobStatus.FAILED}:
                    prior_verdict = job.status.value
                    break
    prior_at = device.last_path_b_at if prior_verdict else None
    failures = _recent_failures(jobs, device, now=now)
    if failures and (prior_at is None or failures[-1].completed_at > prior_at):
        prior_verdict, prior_at = "failed", failures[-1].completed_at
    progress = dict(last_verdict=prior_verdict, last_verdict_at=prior_at,
                    runtime_result=current_runtime_result(device, device_jobs))
    if category is CertificationBlockCategory.CLASS_UNQUALIFIED:
        from hypermesh_service.experimental_classes import DARWIN_LAB_CLASS_ID
        from hypermesh_service.strix_vulkan import VULKAN_HARDWARE_CLASSES

        if device.class_id in {DARWIN_LAB_CLASS_ID, *VULKAN_HARDWARE_CLASSES}:
            if owner_closure_pending(device):
                return CertificationProgress(state="blocked", reason="owner_closure_draining", **progress)
            if occupied_for_certification(store, device):
                return CertificationProgress(state="blocked", reason="host_occupied", **progress)
            return CertificationProgress(state="waiting", reason="native_certification", **progress)
        return CertificationProgress(state="unsupported", reason=category.value, **progress)
    waiting_categories = {
        CertificationBlockCategory.CERTIFIED,
        CertificationBlockCategory.INVENTORY_DRIFT,
        CertificationBlockCategory.STALE_CERTIFICATE,
        CertificationBlockCategory.UNCERTIFIED_IDLE,
        CertificationBlockCategory.UNCERTIFIED_PENDING,
        CertificationBlockCategory.UNCERTIFIED_RETRY_WAIT,
        CertificationBlockCategory.SUSPENDED_MEASUREMENT,
    }
    if category not in waiting_categories:
        return CertificationProgress(state="blocked", reason=category.value, **progress)

    changed_at = device.environment_changed_at
    if any(
        job.status is JobStatus.PENDING
        and job.environment_hash == device.observed_environment_hash
        and (changed_at is None or job.created_at >= changed_at)
        and now - job.created_at < CERT_JOB_PENDING_MAX_AGE
        for job in device_jobs
    ):
        # Assignment status does not indicate whether the benchmark has started.
        return CertificationProgress(state="pending", **progress)
    if category is CertificationBlockCategory.CERTIFIED:
        return CertificationProgress(state="certified", **progress)
    if device.required_certification_protocol:
        from hypermesh_service.sustained_certification import capable

        if not capable(store, device, now):
            return CertificationProgress(state="blocked", reason="required_protocol_unavailable", **progress)
    retry_at = retry_backoff_until(device, jobs, now=now)
    if retry_at is not None and retry_at > now:
        return CertificationProgress(state="retry_scheduled", retry_at=retry_at, **progress)
    reason = category.value if category in {
        CertificationBlockCategory.INVENTORY_DRIFT,
        CertificationBlockCategory.STALE_CERTIFICATE,
    } else "awaiting_assignment"
    return CertificationProgress(state="waiting", reason=reason, **progress)
