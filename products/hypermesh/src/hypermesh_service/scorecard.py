"""Host measurements retain configured runtime references and separate model hashes.

Catalog rates match the configured channel or historical digest. A moving
channel is not an observed immutable binary identity and is never rewritten
from a host observation. Existing lab authorization still controls promotion.
"""

from __future__ import annotations

import math
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from fastapi import HTTPException

from hypermesh_service.catalog_pack import PACK_ID, oci_repo_digest, runtime_reference
from hypermesh_service.domain.models import Device, PathBState, ScorecardRecord
from hypermesh_service.store import HypermeshStore

if TYPE_CHECKING:
    from hypermesh_service.program_client import ProgramClient


def _required_missing(device: Device, *, image_hash: str, runtime: str) -> list[str]:
    missing: list[str] = []
    if not (device.class_id or "").strip():
        missing.append("class_id")
    if not (device.serial or "").strip():
        missing.append("serial")
    if not image_hash:
        missing.append("image_hash")
    if not runtime:
        missing.append("runtime")
    return missing


async def record_agent_scorecard(assigned, store, tenant_id, device, **fields):
    from starlette.concurrency import run_in_threadpool
    from hypermesh_service.fleet_benchmarks import fleet_job

    if fleet_job(assigned):
        return await run_in_threadpool(record_scorecard, store, tenant_id, device, **fields)
    return record_scorecard(store, tenant_id, device, **fields)


def record_scorecard(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    device: Device,
    *,
    catalog_id: str,
    image_hash: str | None,
    runtime: str | None,
    prompt_pack: str | None,
    sample_ms: int | None,
    decode_tok_s: float | None,
    sustained: bool,
    thermal_c: float | None,
    image_ref: str | None = None,
    host_version: str | None = None,
    source_repo: str | None = None,
    source_commit: str | None = None,
    source_path: str | None = None,
    content_sha256: str | None = None,
    recorded_at: datetime | None = None,
    tag_catalog: bool = True,
    environment_hash: str | None = None,
    certification_job_id: uuid.UUID | None = None,
    certification_evidence: bool = True,
    measurement=None,
) -> ScorecardRecord:
    """Store one measured report. Empty identity fields fail. Peak is not a pass."""

    from hypermesh_service.fleet_benchmarks import fleet_job
    job = None
    if not certification_evidence:
        if environment_hash is not None or certification_job_id is not None:
            raise HTTPException(422, "Historical measurements cannot claim certification evidence")
        tag_catalog = False
    if certification_evidence and device.observed_environment_hash is not None and environment_hash != device.observed_environment_hash:
        raise HTTPException(409, "Scorecard software differs from latest heartbeat")
    if certification_evidence and device.observed_environment_hash is not None:
        from hypermesh_service.domain.models import JobStatus, JobKind
        job = store.jobs_for(tenant_id).get(certification_job_id)
        # Compact samples precede the verdict; the host sends lab samples
        # after a successful result. Only the current result gets that window.
        completed_lab = bool(job is not None and job.kind is JobKind.PATH_B
            and job.status is JobStatus.PASSED and job.completed_at is not None
            and job.completed_at == device.last_path_b_at
            and device.certified_environment_hash == environment_hash
            and timedelta(0) <= datetime.now(UTC) - job.completed_at < timedelta(minutes=5))
        if (job is None or job.device_id != device.id or (job.status is not JobStatus.PENDING and not completed_lab and not fleet_job(job))
            or job.kind not in {JobKind.COMPACT_CERT, JobKind.PATH_B}
            or job.environment_hash != environment_hash or job.catalog_id != catalog_id):
            raise HTTPException(409, "Scorecard requires its pending certification job or current lab result")
        # Compact renewals measure the host against the program's envelope;
        # they must not recalibrate that envelope to their own sample.
        if job.kind is JobKind.COMPACT_CERT:
            tag_catalog = False
    managed = job is not None and fleet_job(job)
    catalog_key = (catalog_id or "").strip()
    entry = store.catalog_for(tenant_id).get(catalog_key)
    if measurement is not None and not managed:
        raise HTTPException(409, "Fleet measurements require a matching assignment")
    if managed and (job.lab_binding["class_id"] != device.class_id or job.runtime != runtime
                    or job.suite_id != prompt_pack or job.image_ref != image_ref or (image_ref and not runtime_reference(image_ref))):
        raise HTTPException(409, "Benchmark sample differs from its assigned class or runtime")
    if entry is None and not managed:
        raise HTTPException(status_code=404, detail="Catalog row not found")
    if entry is not None and entry.class_id != device.class_id and not managed:
        raise HTTPException(status_code=422, detail="catalog class does not match this box")
    digest = (image_hash or "").strip()
    runtime_name = (runtime or "").strip()
    missing = _required_missing(device, image_hash=digest, runtime=runtime_name)
    if missing:
        raise HTTPException(
            status_code=422,
            detail=f"scorecard required fields empty: {', '.join(missing)}",
        )
    if oci_repo_digest(digest):
        raise HTTPException(
            status_code=422,
            detail="image_hash is a host or artifact hash, not an OCI pin",
        )
    measured = (
        decode_tok_s
        if decode_tok_s is not None and math.isfinite(decode_tok_s) and decode_tok_s > 0
        else None
    )
    sample = sample_ms if sample_ms is not None and sample_ms > 0 else None
    if measured is not None and sample is None:
        measured = None
    # Peak without a timed sample is not a sustained pass.
    hot = bool(sustained and measured is not None and sample is not None)
    when = recorded_at if recorded_at is not None else datetime.now(UTC)
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    if managed:
        if measurement and measurement.metric != "tokens_per_second":
            hot = bool(sustained and sample)
            measured = None
        evidence = {
            "measurement": measurement.model_dump(mode="json") if measurement else None,
            "image_hash": digest,
            "decode_tok_s": measured, "sample_ms": sample, "thermal_c": thermal_c,
            "measured_at": when.isoformat(), "sustained": hot,
        }
        won, current = store.claim_job_result(tenant_id, job.id, {"certification_evidence": evidence})
        if not won:
            prior = dict(current.certification_evidence or {}) if current else {}
            timestamp = prior.pop("measured_at", None)
            if not timestamp or prior != {k: v for k, v in evidence.items() if k != "measured_at"}:
                raise HTTPException(409, "Benchmark assignment already has different evidence")
            when = datetime.fromisoformat(timestamp)
    existing = None if managed else next(
        (
            row
            for row in store.scorecards_for(tenant_id).values()
            if row.device_id == device.id and row.catalog_id == catalog_key
        ),
        None,
    )
    if job is not None and job.status is JobStatus.PASSED and existing is not None and existing.certification_job_id == job.id:
        return existing
    entry = store.catalog_for(tenant_id).get(catalog_key)
    catalog_digest = runtime_reference(entry.image_ref) if entry is not None else ""
    if (
        existing is not None
        and existing.recorded_at > when
        and qualifying_decode(existing, catalog_digest) is not None
    ):
        return existing
    row = ScorecardRecord(
        certification_fresh=False if not certification_evidence else None,
        id=job.id if managed else existing.id if existing is not None else uuid.uuid4(),
        tenant_id=tenant_id,
        device_id=device.id,
        catalog_id=catalog_key,
        class_id=device.class_id,
        serial=device.serial or "",
        environment_hash=environment_hash,
        certification_job_id=certification_job_id,
        image_hash=digest,
        runtime=runtime_name,
        prompt_pack=(prompt_pack or "").strip() or PACK_ID,
        image_ref=(
            runtime_reference(image_ref) if certification_evidence
            else oci_repo_digest(image_ref)
        ) or None,
        host_version=(host_version or "").strip() or None,
        source_repo=(source_repo or "").strip() or None,
        source_commit=(source_commit or "").strip() or None,
        source_path=(source_path or "").strip() or None,
        content_sha256=(content_sha256 or "").strip() or None,
        sample_ms=sample,
        decode_tok_s=measured,
        sustained=hot,
        thermal_c=thermal_c,
        recorded_at=when,
    )
    if managed:
        return row
    store.scorecards_for(tenant_id)[row.id] = row
    # Catalog inheritance: only lab envelope soaks stamp certified and runtime.
    # A bench-file import records the rate and leaves certified alone.
    if tag_catalog and device.lab and device.path_b_state is PathBState.GREEN and catalog_authorized(store, tenant_id, row):
        _tag_catalog(store, tenant_id, row)
    refresh_catalog_tokens(
        store,
        tenant_id,
        catalog_key,
        incoming_qualifies=(catalog_authorized(store, tenant_id, row)
            and qualifying_decode(row, catalog_digest) is not None),
    )
    return row


async def maybe_record_lab_envelope(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    device: Device,
    row: ScorecardRecord,
    *,
    program: ProgramClient | None = None,
) -> bool:
    """Lab timed sample → AIuditor class envelope. Catalog stamp stays on Hypermesh."""

    from hypermesh_service.program_client import LocalProgramClient

    from hypermesh_service.lab_reports import scorecard_authority
    authority = scorecard_authority(store, tenant_id, device, row)
    if authority is None:
        return False
    entry = store.catalog_for(tenant_id)[row.catalog_id]
    file_hash, quant = entry.file_hash, entry.quant
    # Legacy PATH_B scorecards do not measure a context window. Only the
    # reviewed qualification protocol can publish that measured capacity.
    context = None
    client = program if program is not None else LocalProgramClient()
    return await client.record_envelope(
        **authority,
        tenant_id=tenant_id,
        class_id=row.class_id,
        catalog_id=row.catalog_id,
        file_hash=file_hash,
        runtime=row.runtime,
        quant=quant,
        context=context,
        fit=True,
        decode_tok_s=row.decode_tok_s,
        thermal_c=row.thermal_c,
    )


def qualifying_decode(row: ScorecardRecord, catalog_digest: str) -> float | None:
    """Sustained finite rate above 0 matching the configured runtime reference."""

    if row.sustained is not True:
        return None
    rate = row.decode_tok_s
    if rate is None or isinstance(rate, bool) or not isinstance(rate, (int, float)):
        return None
    if not math.isfinite(rate) or rate <= 0:
        return None
    if not catalog_digest or runtime_reference(row.image_ref) != catalog_digest:
        return None
    if row.class_id is None:
        return None
    return float(rate)


def catalog_authorized(store, tenant_id, row):
    """Certification measurements stay staged until authorized lab acceptance."""
    if row.certification_job_id is None and row.environment_hash is None:
        return True  # Existing unbound historical bench-import semantics.
    from hypermesh_service.lab_reports import scorecard_authority
    device = store.devices_for(tenant_id).get(row.device_id)
    return device is not None and scorecard_authority(store, tenant_id, device, row) is not None


def latest_catalog_rate(store: HypermeshStore, tenant_id: uuid.UUID, catalog_id: str) -> float | None:
    """Newest qualifying scorecard for this catalog row and its hardware class."""

    entry = store.catalog_for(tenant_id).get(catalog_id)
    if entry is None:
        return None
    want = runtime_reference(entry.image_ref)
    if not want:
        return None
    best: float | None = None
    best_at: datetime | None = None
    for row in store.scorecards_for(tenant_id).values():
        if (row.catalog_id != entry.id or row.class_id != entry.class_id
                or not catalog_authorized(store, tenant_id, row)):
            continue
        rate = qualifying_decode(row, want)
        if rate is None:
            continue
        if best_at is None or row.recorded_at >= best_at:
            best = rate
            best_at = row.recorded_at
    return best


def refresh_catalog_tokens(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    catalog_id: str,
    *,
    incoming_qualifies: bool,
) -> None:
    """Write the latest qualifying rate. A non-qualifying report changes nothing."""

    if not incoming_qualifies:
        return
    entry = store.catalog_for(tenant_id).get(catalog_id)
    if entry is None or entry.benchmark_revision:
        return
    rate = latest_catalog_rate(store, tenant_id, catalog_id)
    if rate is None or entry.tokens_per_sec == rate:
        return
    store.catalog_for(tenant_id)[entry.id] = entry.model_copy(
        update={"tokens_per_sec": rate}
    )


def _tag_catalog(store: HypermeshStore, tenant_id: uuid.UUID, row: ScorecardRecord) -> None:
    """Lab envelope tags runtime without rewriting the configured reference."""

    digest = runtime_reference(row.image_ref)
    if not digest or row.decode_tok_s is None:
        return
    entry = store.catalog_for(tenant_id).get(row.catalog_id)
    if entry is None or entry.benchmark_revision or entry.class_id != row.class_id or not row.sustained or (entry.image_ref and digest != entry.image_ref):
        return
    from hypermesh_service.domain.models import CatalogOrigin
    if entry.admission_id is not None and entry.origin is not CatalogOrigin.UPLOAD:
        # Quarantine evidence precedes AIuditor's named human allow.
        return
    store.catalog_for(tenant_id)[entry.id] = entry.model_copy(
        update={
            "certified": True,
            "runtime": row.runtime,
        }
    )
