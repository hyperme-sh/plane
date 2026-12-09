"""Read-only catalog badges from certification and pending lab soak jobs."""

from __future__ import annotations

import uuid
from typing import Literal

from hypermesh_service.domain.models import CatalogEntry, JobKind, JobStatus
from hypermesh_service.store import HypermeshStore


def pending_soak_catalog_ids(store: HypermeshStore, tenant_id: uuid.UUID) -> set[str]:
    devices = store.devices_for(tenant_id)
    catalog = store.catalog_for(tenant_id)
    return {
        job.catalog_id
        for job in store.jobs_for(tenant_id).values()
        if job.kind is JobKind.PATH_B
        and job.status is JobStatus.PENDING
        and job.catalog_id in catalog
        and (device := devices.get(job.device_id)) is not None
        and device.lab
        and device.class_id == catalog[job.catalog_id].class_id
    }


def catalog_certification_state(
    entry: CatalogEntry, pending: set[str]
) -> Literal["certified", "soak_pending", "candidate"]:
    if entry.certified:
        return "certified"
    return "soak_pending" if entry.id in pending else "candidate"
