"""Certified host-to-model pairs for renter and host desks.

A pair is one device and one catalog row. All three must hold:

1. The device is certified (path_b_state green).
2. The catalog row is certified.
3. The latest scorecard for that device_id and catalog_id, by recorded_at,
   has sustained true.

A newer scorecard with sustained false drops the pair. The device, the
catalog row, and that scorecard must share class_id. Different classes are
different power modes and do not pair.

Renter views expose catalog ids, device ids, and public labels. They do not
copy serial, tok/s, or thermal fields off the scorecard.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime

from hypermesh_service.certification_state import catalog_certification_state, pending_soak_catalog_ids
from hypermesh_service.catalog_pack import visible_catalog_row
from hypermesh_service.domain.models import (
    CatalogEntry,
    CertifiedHostRef,
    Device,
    JobStatus,
    PathBState,
    RenterCatalogEntry,
    ScorecardRecord,
)
from hypermesh_service.store import HypermeshStore


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _newer(row: ScorecardRecord, prev: ScorecardRecord) -> bool:
    return _utc(row.recorded_at) > _utc(prev.recorded_at)


def latest_scorecards(
    store: HypermeshStore, tenant_id: uuid.UUID
) -> dict[tuple[uuid.UUID, str], ScorecardRecord]:
    """Newest scorecard per device_id + catalog_id. Ties keep the earlier row."""

    store.reload_host_eligibility(tenant_id, tables=("scorecards",))
    latest: dict[tuple[uuid.UUID, str], ScorecardRecord] = {}
    for row in store.scorecards_for(tenant_id).values():
        key = (row.device_id, row.catalog_id)
        prev = latest.get(key)
        if prev is None or _newer(row, prev):
            latest[key] = row
    return latest


def pair_is_certified(
    device: Device, entry: CatalogEntry, scorecard: ScorecardRecord | None
) -> bool:
    from hypermesh_service.recertification import certification_current, scorecard_fresh
    if not certification_current(device) or (scorecard is not None and scorecard_fresh(device, scorecard) is False):
        return False
    if device.path_b_state is not PathBState.GREEN:
        return False
    if entry.certified is not True:
        return False
    if scorecard is None or scorecard.sustained is not True:
        return False
    if device.class_id != entry.class_id:
        return False
    if scorecard.class_id != device.class_id:
        return False
    return True


def _current_test_sample(card, entry, jobs):
    if os.getenv("HYPERMESH_DEPLOYMENT_TIER") != "test" or not card.certification_job_id:
        return True
    from hypermesh_service.scoped_enrollment import SHARED_SERIAL_PREFIX

    if not card.serial.startswith(SHARED_SERIAL_PREFIX):
        return True
    source = jobs.get(card.certification_job_id)
    if source is None:
        return False
    binding = source.lab_binding or {}
    if not binding.get("fleet_plan_id"):
        return True
    return (source.status is JobStatus.PASSED and source.device_id == card.device_id
            and source.catalog_id == entry.id and source.file_hash == entry.file_hash == card.image_hash
            and source.runtime == entry.runtime and source.environment_hash == card.environment_hash
            and binding.get("model_revision") == str(entry.benchmark_revision))


def certified_device_catalog_pairs(
    store: HypermeshStore, tenant_id: uuid.UUID
) -> list[tuple[Device, CatalogEntry]]:
    devices = store.devices_for(tenant_id)
    catalog = store.catalog_for(tenant_id)
    from hypermesh_service.certification_convergence import NON_MEASUREMENT_REASONS
    from hypermesh_service.recertification import CERT_KINDS

    store.reload_host_eligibility(tenant_id, tables=("jobs",))
    certification_failures = {}
    fleet_outcomes = {}
    jobs = store.jobs_for(tenant_id)
    for job in jobs.values():
        managed = (job.lab_binding or {}).get("fleet_plan_id")
        if (job.kind not in CERT_KINDS or not job.completed_at or not job.catalog_id
                or not job.file_hash or not job.environment_hash
                or job.dispatch_skip_reason in NON_MEASUREMENT_REASONS):
            continue
        key = (job.device_id, job.catalog_id, job.file_hash, job.environment_hash)
        when = _utc(job.completed_at)
        if managed:
            entry = catalog.get(job.catalog_id)
            if (entry is not None and entry.runtime == job.runtime
                    and job.status in {JobStatus.PASSED, JobStatus.FAILED}
                    and (key not in fleet_outcomes or when > fleet_outcomes[key][0])):
                fleet_outcomes[key] = (when, job.status)
        elif job.status is JobStatus.FAILED:
            if key not in certification_failures or when > certification_failures[key]:
                certification_failures[key] = when
    pairs: list[tuple[Device, CatalogEntry]] = []
    for card in latest_scorecards(store, tenant_id).values():
        device = devices.get(card.device_id)
        entry = catalog.get(card.catalog_id)
        if device is None or entry is None:
            continue
        if not _current_test_sample(card, entry, jobs):
            continue
        key = (card.device_id, entry.id, entry.file_hash, card.environment_hash)
        recorded = _utc(card.recorded_at)
        failure = certification_failures.get(key)
        if failure is not None and failure >= recorded:
            continue
        fleet_outcome = fleet_outcomes.get(key)
        if fleet_outcome is not None and fleet_outcome[1] is JobStatus.FAILED and fleet_outcome[0] >= recorded:
            continue
        if pair_is_certified(device, entry, card):
            pairs.append((device, entry))
    return pairs


def _public_label(device: Device) -> str:
    from hypermesh_service.leases import renter_public_label

    return renter_public_label(device)


def certified_catalog_ids_by_device(
    store: HypermeshStore, tenant_id: uuid.UUID
) -> dict[uuid.UUID, list[str]]:
    grouped: dict[uuid.UUID, list[str]] = {}
    for device, entry in certified_device_catalog_pairs(store, tenant_id):
        grouped.setdefault(device.id, []).append(entry.id)
    for catalog_ids in grouped.values():
        catalog_ids.sort()
    return grouped


def certified_hosts_by_catalog(
    store: HypermeshStore, tenant_id: uuid.UUID
) -> dict[str, list[CertifiedHostRef]]:
    grouped: dict[str, list[CertifiedHostRef]] = {}
    for device, entry in certified_device_catalog_pairs(store, tenant_id):
        grouped.setdefault(entry.id, []).append(
            CertifiedHostRef(device_id=device.id, public_label=_public_label(device))
        )
    for refs in grouped.values():
        refs.sort(key=lambda ref: (ref.public_label, str(ref.device_id)))
    return grouped


def list_renter_catalog(
    store: HypermeshStore, tenant_id: uuid.UUID
) -> list[RenterCatalogEntry]:
    """Same rows as the public catalog, plus certified host chips.

    Measured rates stay on the public catalog. This view does not copy them.
    """

    public_ids = {row.id for row in store.classes_for(tenant_id).values() if row.public_sku}
    hosts = certified_hosts_by_catalog(store, tenant_id)
    pending = pending_soak_catalog_ids(store, tenant_id)
    out: list[RenterCatalogEntry] = []
    for row in store.catalog_for(tenant_id).values():
        if row.class_id not in public_ids:
            continue
        if not visible_catalog_row(row):
            continue
        out.append(
            RenterCatalogEntry(
                id=row.id,
                artifact_name=row.artifact_name,
                class_id=row.class_id,
                certified=row.certified,
                certification_state=catalog_certification_state(row, pending),
                quant=row.quant,
                format=row.format,
                runtime=row.runtime,
                advertised_context=row.advertised_context,
                per_1k_token_cents=row.per_1k_token_cents,
                loaded_hour_min_cents=row.loaded_hour_min_cents,
                image_ref=row.image_ref,
                size_bytes=row.size_bytes,
                certified_hosts=hosts.get(row.id, []),
            )
        )
    return out
