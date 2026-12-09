"""Portal-safe AGX bench run reads.

Wires ``Device.path_b_state`` / ``last_path_b_at`` and existing ``path_b``
jobs. There is no llama-bench / tegrastats measurement store. Measured
fields stay null. Raw ops dumps stay off this surface (ops-ACL only).
"""

from __future__ import annotations

from hypermesh_service.domain.models import (
    CertJob,
    Device,
    JobStatus,
    PathBDeviceRuns,
    PathBRun,
    PathBState,
)

# Keys that must never appear on renter/portal bench run reads.
RAW_OPS_DUMP_KEYS = frozenset(
    {
        "llama_bench",
        "llama-bench",
        "llama_bench_raw",
        "tegrastats",
        "tegrastats_raw",
        "raw",
        "raw_dump",
        "ops_dump",
        "ops_acl",
    }
)


def run_path_b_state(job: CertJob, device: Device) -> PathBState:
    """Map a stored job result. Never derive a run from device state alone."""

    if job.status is JobStatus.PASSED:
        return PathBState.GREEN
    if job.status is JobStatus.FAILED:
        return PathBState.SUSPENDED
    return device.path_b_state


def path_b_run_from_job(job: CertJob, device: Device) -> PathBRun:
    """Project a path_b job. Heartbeat thermal / uptime are not bench numbers."""

    return PathBRun(
        run_id=job.id,
        device_id=job.device_id,
        class_id=device.class_id,
        suite_id=job.suite_id,
        status=job.status,
        path_b_state=run_path_b_state(job, device),
        created_at=job.created_at,
        completed_at=job.completed_at,
        tokens_per_sec=None,
        power_w=None,
        thermal_c=None,
    )


def path_b_device_runs(device: Device, jobs: list[CertJob]) -> PathBDeviceRuns:
    runs = [path_b_run_from_job(job, device) for job in jobs]
    return PathBDeviceRuns(
        device_id=device.id,
        class_id=device.class_id,
        path_b_state=device.path_b_state,
        last_path_b_at=device.last_path_b_at,
        runs=runs,
    )
