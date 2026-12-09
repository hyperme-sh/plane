"""Brewnix site-token jobs plus last-known Host sell_state.

Enqueues ``lease_stop`` and reads jobs scoped to the site.
Enqueue is not an apply. ``GET /site/devices/{id}`` echoes Host-reported
``sell_state`` (heartbeat / sell_pause result). No prompt bodies / packet payloads.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator

from hypermesh_service.domain.models import (
    CertJob,
    Device,
    JobKind,
    JobStatus,
    SellState,
    SiteMachinePrincipal,
    optional_site_id,
)
from hypermesh_service.leases import enqueue_lease_stop
from hypermesh_service.site_auth import INVALID_SITE_TOKEN, require_token_site_id
from hypermesh_service.sites import site_token_may_act
from hypermesh_service.store import HypermeshStore

SITE_JOB_NOT_FOUND = "Job not found"
DEVICE_NOT_IN_SITE = "Device not found"
LEASE_NOT_FOUND = "Lease not found"
LEASE_ID_REQUIRED = "lease_stop requires lease_id"


class SiteJobCreate(BaseModel):
    """Locked bodies: sell_pause {device_id, until?}; lease_stop {device_id, lease_id}."""

    kind: Literal[JobKind.LEASE_STOP, JobKind.SELL_PAUSE]
    device_id: uuid.UUID
    site_id: str | None = None
    lease_id: uuid.UUID | None = None
    until: datetime | None = None

    @field_validator("site_id", mode="before")
    @classmethod
    def _optional_site_id(cls, value: object) -> str | None:
        return optional_site_id(value)

    @field_validator("lease_id", mode="before")
    @classmethod
    def _empty_lease_id(cls, value: object) -> object:
        if value == "":
            return None
        return value

    @model_validator(mode="after")
    def _locked_fields(self) -> SiteJobCreate:
        if self.kind is JobKind.SELL_PAUSE and self.lease_id is not None:
            raise ValueError("sell_pause does not take lease_id")
        if self.kind is JobKind.LEASE_STOP and self.until is not None:
            raise ValueError("lease_stop does not take until")
        if self.kind is JobKind.LEASE_STOP and self.lease_id is None:
            raise ValueError(LEASE_ID_REQUIRED)
        return self


class SiteJobView(BaseModel):
    """Poll shape. ``passed`` is null while pending. Host-reported sell_state only."""

    job_id: uuid.UUID
    kind: JobKind
    device_id: uuid.UUID
    lease_id: uuid.UUID | None = None
    status: JobStatus
    until: datetime | None = None
    sell_state: SellState | None = None
    passed: bool | None = Field(
        default=None,
        description="Null while pending. Never true with sell_state n/a on sell_pause.",
    )
    completed_at: datetime | None = None
    created_at: datetime


class SiteHostPosture(BaseModel):
    """Last Host-reported sell posture for a site-scoped box.

    Live source is heartbeat (and ``sell_pause`` result, which writes the same
    device field). ``lease_stop`` does not carry ``sell_state``. Not
    ``path_b_state``. Not ``fyber.receipt/v0``.
    """

    device_id: uuid.UUID
    site_id: str
    sell_state: SellState = Field(
        description="Host-reported. selling | paused | draining | off | n/a.",
    )
    last_heartbeat_at: datetime | None = None


def device_to_site_posture(device: Device) -> SiteHostPosture:
    """Echo last Host report. Caller must already have site-scoped the box."""

    if not device.site_id:
        raise HTTPException(status_code=404, detail=DEVICE_NOT_IN_SITE)
    return SiteHostPosture(
        device_id=device.id,
        site_id=device.site_id,
        sell_state=device.sell_state,
        last_heartbeat_at=device.last_heartbeat_at,
    )


def job_to_site_view(job: CertJob) -> SiteJobView:
    passed: bool | None
    if job.status is JobStatus.PENDING:
        passed = None
    else:
        passed = job.status is JobStatus.PASSED
    return SiteJobView(
        job_id=job.id,
        kind=job.kind,
        device_id=job.device_id,
        lease_id=job.lease_id,
        status=job.status,
        until=job.until,
        sell_state=job.sell_state,
        passed=passed,
        completed_at=job.completed_at,
        created_at=job.created_at,
    )


def device_in_site(
    store: HypermeshStore,
    principal: SiteMachinePrincipal,
    device_id: uuid.UUID,
) -> Device:
    """Token site_id scopes the device; its organization must own the site.

    Missing, other-site, unbound, or another organization's device → 404.
    """

    device = store.devices_for(principal.tenant_id).get(device_id)
    if device is None or device.site_id != principal.site_id:
        raise HTTPException(status_code=404, detail=DEVICE_NOT_IN_SITE)
    if not site_token_may_act(store, principal, device):
        raise HTTPException(status_code=404, detail=DEVICE_NOT_IN_SITE)
    return device


def site_job_or_404(
    store: HypermeshStore,
    principal: SiteMachinePrincipal,
    job_id: uuid.UUID,
) -> CertJob:
    job = store.jobs_for(principal.tenant_id).get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=SITE_JOB_NOT_FOUND)
    device = store.devices_for(principal.tenant_id).get(job.device_id)
    if device is None or device.site_id != principal.site_id:
        raise HTTPException(status_code=404, detail=SITE_JOB_NOT_FOUND)
    if not site_token_may_act(store, principal, device):
        raise HTTPException(status_code=404, detail=SITE_JOB_NOT_FOUND)
    if job.kind not in {JobKind.LEASE_STOP, JobKind.SELL_PAUSE}:
        raise HTTPException(status_code=404, detail=SITE_JOB_NOT_FOUND)
    return job


def enqueue_site_job(
    store: HypermeshStore,
    principal: SiteMachinePrincipal,
    body: SiteJobCreate,
) -> CertJob:
    if body.site_id is not None:
        require_token_site_id(principal, body.site_id)
    device = device_in_site(store, principal, body.device_id)
    if body.kind is JobKind.SELL_PAUSE:
        raise HTTPException(403, "A human tenant session is required to change selling")
    insert = _insert_while_token_live(store, principal)
    if body.lease_id is None:
        raise HTTPException(status_code=422, detail=LEASE_ID_REQUIRED)
    lease = store.leases_for(principal.tenant_id).get(body.lease_id)
    if lease is None or lease.device_id != device.id:
        raise HTTPException(status_code=404, detail=LEASE_NOT_FOUND)
    job = enqueue_lease_stop(store, lease, insert=insert)
    if job is None:
        raise HTTPException(status_code=404, detail=LEASE_NOT_FOUND)
    return job


def _insert_while_token_live(store: HypermeshStore, principal: SiteMachinePrincipal):
    """Store a new site job only while the request's token is still live.

    The insert holds a share lock on the token row, so it runs either before
    an owner change revokes the token (the job then belongs to the previous
    owner's device, which the request was allowed to act on) or after it, in
    which case nothing is stored and the request gets 401. No job a Host could
    pull is ever written for a revoked token.
    """

    def insert(job: CertJob) -> None:
        if not store.insert_job_if_site_token_live(job, principal.token_id):
            raise HTTPException(status_code=401, detail=INVALID_SITE_TOKEN)

    return insert
