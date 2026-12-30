"""Bind an approved private scope to an existing unpaid P1 offer, then use its checkout."""

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import case, or_, select, update

from hypermesh_service.recertification import certification_current
from hypermesh_service.persist import PROVISIONAL_CLAIM_SECONDS
from hypermesh_service.models import (
    HypermeshDevice,
    HypermeshJob,
    HypermeshLease,
    HypermeshModelValidation,
)
from hypermesh_service.private_models.admission_client import admission_client
from hypermesh_service.private_models.admission_contracts import (
    authority_payload, authority_target_hash, canonical_hash,
)
from hypermesh_service.private_models.database import transaction
from hypermesh_service.private_models.routes import (
    get_active_tenant_role_member,
    owned_revision,
    principal,
)
from hypermesh_service.private_models.runtime_profiles import profile_by_id
from hypermesh_service.private_models.validation import (
    authority,
    ensure_disk,
    frozen_target,
    owner_active,
)

from hypermesh_service.domain.models import placement_blocked

router = APIRouter(prefix="/hypermesh/private-models", tags=["private-model-placement"])


_ACTIVE_POLLS = set()


@asynccontextmanager
async def model_poll_slot(device):
    if not any(os.environ.get(flag) == "1" for flag in (
        "HYPERMESH_MODEL_RENTER_ENABLED", "HYPERMESH_MODEL_LAB_ENABLED", "HYPERMESH_MODEL_OPERATIONS_ENABLED",
    )):
        yield
        return
    key = (device.tenant_id, device.id)
    if key in _ACTIVE_POLLS:
        raise HTTPException(429, "A model job poll is already in progress", headers={"Retry-After": "1"})
    from hypermesh_service.private_models import poll_claim
    token = uuid.uuid4()
    _ACTIVE_POLLS.add(key)
    acquired = False
    try:
        acquired = await poll_claim.acquire(device, token)
        if not acquired:
            raise HTTPException(429, "A model job poll is already in progress", headers={"Retry-After": "1"})
        try:
            async with asyncio.timeout(60):
                yield
                if not await poll_claim.live(device, token):
                    raise HTTPException(409, "Model job poll ownership expired")
        except TimeoutError:
            raise HTTPException(503, "Model job poll timed out") from None
    finally:
        try:
            if acquired:
                await poll_claim.release(device, token)
        finally:
            _ACTIVE_POLLS.discard(key)


@asynccontextmanager
async def private_result_slot(store, tenant_id, device_id):
    from types import SimpleNamespace
    from hypermesh_service.persist import SqlPersistSession
    device = SimpleNamespace(tenant_id=tenant_id, id=device_id)
    if isinstance(getattr(store, "_persist", None), SqlPersistSession):
        async with model_poll_slot(device):
            yield
        return
    key = (tenant_id, device_id)
    if key in _ACTIVE_POLLS:
        raise HTTPException(429, "A private result is already being processed", headers={"Retry-After": "1"})
    _ACTIVE_POLLS.add(key)
    try:
        yield
    finally:
        _ACTIVE_POLLS.discard(key)


def enabled():
    if os.environ.get("HYPERMESH_MODEL_RENTER_ENABLED") != "1":
        raise HTTPException(503, "Private model renter placement is unavailable")


async def approved(session, tenant, row, *, check_authority=True):
    if (
        row is None
        or row.state != "reported"
        or not row.evidence
        or row.evidence.get("soak_passed") is not True
        or row.evidence.get("egress_ok") is not True
        or not row.evidence.get("egress_reason")
    ):
        raise HTTPException(409, "Completed private runtime validation is required")
    await owner_active(session, tenant, row.owner_sub)
    revision = await owned_revision(session, tenant, row.owner_sub, row.revision_id)
    if (
        frozen_target(revision, profile_by_id(row.profile_id)) != row.target
        or authority_target_hash(row.target) != row.target_sha256
    ):
        raise HTTPException(409, "Reviewed private revision or runtime scope changed")
    if check_authority:
        binding = (row.id, row.target_sha256, canonical_hash(row.target),
                   canonical_hash(row.evidence), row.lab_job_id, row.lab_device_id)
        await session.commit()
        try:
            await approved_authority(tenant, row)
        finally:
            # Refresh the caller's attached objects, including on rejection,
            # before a lifecycle caller can act on the authority response.
            await set_current_tenant_id_guc(session, tenant)
            await session.refresh(row, with_for_update=True)
            await session.refresh(revision, with_for_update=True)
        current = (row.id, row.target_sha256, canonical_hash(row.target),
                   canonical_hash(row.evidence), row.lab_job_id, row.lab_device_id)
        if current != binding:
            raise HTTPException(409, "Private admission changed while checking authority")
        return await approved(session, tenant, row, check_authority=False)
    return revision


async def approved_authority(tenant, row):
    async with admission_client(tenant) as client:
        state = await authority(client, row)
        if state.get("status") != "allowed" or state.get("evidence") != authority_payload(row.evidence):
            raise HTTPException(409, "Matching scoped human admission is required")


def host_ready(device, target, *, already_claimed=False):
    from hypermesh_service.domain.models import MARKETPLACE_SELL_STATES

    if (
        device is None
        or (device.private_host and not already_claimed)
        or device.archived_at is not None
        or not device.enrolled
        or device.lab
        or device.host_type != "model"
        or placement_blocked(device, already_claimed=already_claimed)
        or device.reboot_required
        or device.path_b_state != "green"
        or not certification_current(device)
        or device.path_a.get("intake_result") != "accepted"
        or device.class_id != target["class_id"]
        or device.sell_state not in MARKETPLACE_SELL_STATES
        or device.last_heartbeat_at is None
        or device.last_heartbeat_at < datetime.now(UTC) - timedelta(seconds=90)
    ):
        raise HTTPException(
            409, "Selected host is no longer eligible for the private target"
        )


@router.get("/{revision_id}/placement-hosts")
async def placement_hosts(request: Request, response: Response, revision_id: uuid.UUID, validation_id: uuid.UUID):
    enabled()
    response.headers["Cache-Control"] = "no-store"
    tenant, subject = await asyncio.to_thread(principal, request)
    async with transaction(tenant) as session:
        member = await get_active_tenant_role_member(session, tenant, keycloak_sub=subject, role="renter")
        if member is None:
            raise HTTPException(403, "Active renter membership required")
        scope = await session.scalar(select(HypermeshModelValidation).where(
            HypermeshModelValidation.tenant_id == tenant,
            HypermeshModelValidation.id == validation_id,
            HypermeshModelValidation.revision_id == revision_id,
            HypermeshModelValidation.owner_sub == subject,
        ))
        if scope is None:
            raise HTTPException(404, "Owned private validation not found")
        await approved(session, tenant, scope)
        now = datetime.now(UTC)
        occupied = select(HypermeshLease.device_id).where(
            HypermeshLease.tenant_id == tenant,
            HypermeshLease.device_id.is_not(None),
            or_(HypermeshLease.status.in_(("paid", "starting", "active", "suspended")),
                (HypermeshLease.status == "offered") & HypermeshLease.billing_record_id.is_(None)
                & (HypermeshLease.created_at > now - timedelta(seconds=PROVISIONAL_CLAIM_SECONDS))),
        )
        reserved = select(HypermeshModelValidation.lab_device_id).where(
            HypermeshModelValidation.tenant_id == tenant,
            HypermeshModelValidation.state == "planned",
            HypermeshModelValidation.expires_at > now,
        )
        hosts = await session.scalars(select(HypermeshDevice).where(
            HypermeshDevice.tenant_id == tenant,
            HypermeshDevice.class_id == scope.target["class_id"],
            HypermeshDevice.id.not_in(occupied), HypermeshDevice.id.not_in(reserved),
        ).order_by(HypermeshDevice.id))
        result = []
        for device in hosts:
            try:
                host_ready(device, scope.target)
                await ensure_disk(session, tenant, device.id, scope.target["size_bytes"])
            except HTTPException as exc:
                if exc.status_code >= 500:
                    raise
                continue
            result.append({"device_id": device.id, "class_id": device.class_id,
                           "online": True, "sell_state": device.sell_state})
        return result


class Placement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    validation_id: uuid.UUID
    lease_id: uuid.UUID


@router.post("/{revision_id}/placements")
async def attach(
    request: Request, response: Response, revision_id: uuid.UUID, body: Placement
):
    enabled()
    response.headers["Cache-Control"] = "no-store"
    tenant, subject = await asyncio.to_thread(principal, request)
    async with transaction(tenant) as session:
        member = await get_active_tenant_role_member(
            session, tenant, keycloak_sub=subject, role="renter"
        )
        if member is None:
            raise HTTPException(403, "Active renter membership required")
        row = await session.scalar(
            select(HypermeshModelValidation).where(
                HypermeshModelValidation.tenant_id == tenant,
                HypermeshModelValidation.id == body.validation_id,
                HypermeshModelValidation.owner_sub == subject,
                HypermeshModelValidation.revision_id == revision_id,
            )
        )
        if row is None:
            raise HTTPException(404, "Owned private validation not found")
        await approved(session, tenant, row)
        from hypermesh_service.private_models.retention import require_new_use
        revision = await owned_revision(session, tenant, subject, revision_id)
        await require_new_use(session, tenant, revision)
        # Do the authority hop before locking a lease used by synchronous billing writers.
        lease = await session.scalar(
            select(HypermeshLease)
            .where(
                HypermeshLease.tenant_id == tenant,
                HypermeshLease.id == body.lease_id,
                HypermeshLease.renter_user_id == member.id,
            )
            .with_for_update()
        )
        if lease is None:
            raise HTTPException(404, "Owned lease offer not found")
        pin = {
            "validation_id": str(row.id),
            "target_sha256": row.target_sha256,
            "target": row.target,
        }
        if lease.private_model is not None:
            if lease.private_model != pin:
                raise HTTPException(409, "Lease already binds another private model")
            return {
                "lease_id": lease.id,
                "revision_id": revision_id,
                "validation_id": row.id,
            }
        if (
            lease.kind != "p1_hardware"
            or lease.status != "offered"
            or lease.failed_at is not None
            or lease.purpose != "renter"
        ):
            raise HTTPException(
                409, "Attach a private model before paying an offered renter P1 lease"
            )
        if lease.class_id != row.target["class_id"] or lease.device_id is None:
            raise HTTPException(
                409, "Lease host class differs from the admitted target"
            )
        device = await session.get(HypermeshDevice, lease.device_id, populate_existing=True)
        host_ready(device, row.target)
        await ensure_disk(session, tenant, device.id, row.target["size_bytes"])
        # An ordinary start queued against the unpaid offer must never win
        # pending-job reuse once this lease binds private weights.
        await session.execute(update(HypermeshJob).where(
            HypermeshJob.tenant_id == tenant, HypermeshJob.lease_id == lease.id,
            HypermeshJob.kind == "lease_start", HypermeshJob.status == "pending",
        ).values(status="failed", dispatch_skip_reason="private_model_attached"))
        lease.private_model = pin
        return {
            "lease_id": lease.id,
            "revision_id": revision_id,
            "validation_id": row.id,
        }


async def authorize_lease(tenant, lease_id, *, job_id=None, device_id=None, require_download=True):
    enabled()
    async with transaction(tenant) as session:
        return await authorize_in_session(
            session, tenant, lease_id, job_id=job_id, device_id=device_id, require_download=require_download
        )


async def authorize_in_session(
    session, tenant, lease_id, *, job_id=None, device_id=None, require_download=True, check_authority=True
):
    enabled()
    lease = await session.scalar(
        select(HypermeshLease).where(
            HypermeshLease.tenant_id == tenant,
            HypermeshLease.id == lease_id,
        )
    )
    if (
        lease is None
        or not lease.private_model
        or lease.status not in ("paid", "starting", "active")
        or lease.failed_at is not None
    ):
        raise HTTPException(409, "Private lease is not paid and live")
    if device_id is not None and lease.device_id != device_id:
        raise HTTPException(403, "Private lease belongs to another device")
    pin = lease.private_model
    row = await session.scalar(
        select(HypermeshModelValidation).where(
            HypermeshModelValidation.tenant_id == tenant,
            HypermeshModelValidation.id == uuid.UUID(pin["validation_id"]),
        )
    )
    if (
        row is None
        or pin["target_sha256"] != row.target_sha256
        or pin["target"] != row.target
    ):
        raise HTTPException(409, "Private lease target binding changed")
    # The device-row start claim fences new work. A start already claimed
    # before closure still needs to fetch its model and report the result.
    already_claimed = lease.status in ("starting", "active")
    # Refuse locally unavailable hosts before spending an admission request.
    local_device = await session.get(HypermeshDevice, lease.device_id, populate_existing=True)
    try:
        host_ready(local_device, row.target, already_claimed=already_claimed)
        if require_download:
            await ensure_disk(session, tenant, local_device.id, row.target["size_bytes"])
    except HTTPException as exc:
        if exc.status_code == 409:
            raise HTTPException(503, "Private host readiness is temporarily unavailable; retry") from None
        raise
    revision = await approved(session, tenant, row, check_authority=check_authority)
    if check_authority:
        await session.refresh(lease, with_for_update=True)
        return await authorize_in_session(
            session, tenant, lease_id, job_id=job_id, device_id=device_id,
            require_download=require_download, check_authority=False,
        )
    owner = await get_active_tenant_role_member(
        session, tenant, keycloak_sub=row.owner_sub, role="renter"
    )
    if owner is None or owner.id != lease.renter_user_id:
        raise HTTPException(403, "Private lease owner permission changed")
    device = await session.get(HypermeshDevice, lease.device_id, populate_existing=True)
    try:
        host_ready(device, row.target, already_claimed=already_claimed)
        if require_download:
            await ensure_disk(session, tenant, device.id, row.target["size_bytes"])
    except HTTPException as exc:
        if exc.status_code == 409:
            raise HTTPException(
                503, "Private host readiness is temporarily unavailable; retry"
            ) from None
        raise
    if job_id is not None:
        job = await session.scalar(
            select(HypermeshJob).where(
                HypermeshJob.tenant_id == tenant,
                HypermeshJob.id == job_id,
                HypermeshJob.lease_id == lease.id,
                HypermeshJob.device_id == device.id,
                HypermeshJob.kind == "lease_start",
                HypermeshJob.status == "pending",
            )
        )
        expected = row.target
        if (
            job is None
            or job.source_ref != f"hmblob:{revision.id}"
            or job.file_hash != f"sha256:{expected['file_sha256']}"
            or job.size_bytes != expected["size_bytes"]
            or job.image_ref != expected["runtime_image"]
            or job.runtime != expected["runtime"]
            or job.catalog_id != f"private-{row.id.hex}"
        ):
            raise HTTPException(
                409, "Private lease job is canceled, completed or changed"
            )
    return lease, row, revision


async def renter_workload(device, job):
    from hypermesh_service.private_models.validation import workload

    _, row, _ = await authorize_lease(
        device.tenant_id, job.lease_id, job_id=job.id, device_id=device.id
    )
    payload = job.to_agent_job()
    pinned = workload(row)
    return payload.model_copy(
        update={
            "backend": pinned.backend,
            "model_configuration": pinned.model_configuration,
            "model_configuration_sha256": pinned.model_configuration_sha256,
        }
    )


async def result_job(tenant, job_id):
    """Read one tenant-scoped job; never hydrate tenant-wide state before host auth."""
    from hypermesh_service.persist import _job_from_row

    async with transaction(tenant) as session:
        row = await session.scalar(
            select(HypermeshJob).where(
                HypermeshJob.tenant_id == tenant, HypermeshJob.id == job_id
            )
        )
        if row is None:
            return None
        return _job_from_row(
            {column.key: getattr(row, column.key) for column in row.__table__.columns}
        )


async def refresh_device_jobs(store, device):
    """Poll at most 100 pending jobs and their leases for one authenticated host."""
    from hypermesh_service.domain.models import CERT_JOB_KINDS
    from hypermesh_service.persist import _job_from_row, _lease_from_row

    async with transaction(device.tenant_id) as session:
        query = select(HypermeshJob).where(
            HypermeshJob.tenant_id == device.tenant_id,
            HypermeshJob.device_id == device.id,
            HypermeshJob.status == "pending",
        )
        if os.environ.get("HYPERMESH_MODEL_OPERATIONS_ENABLED") != "1":
            query = query.where(HypermeshJob.kind != "model_evict")
        if os.environ.get("HYPERMESH_MODEL_RENTER_ENABLED") != "1":
            # Operations-only rollout: stops and evictions load, private starts do not.
            query = query.where(or_(
                HypermeshJob.kind != "lease_start",
                HypermeshJob.source_ref.is_(None),
                HypermeshJob.source_ref.not_like("hmblob:%"),
            ))
        rows = list(await session.scalars(query.order_by(
            case((HypermeshJob.kind.in_([kind.value for kind in CERT_JOB_KINDS]), 1), else_=0),
            HypermeshJob.created_at, HypermeshJob.id,
        ).limit(100)))
        jobs = [_job_from_row({c.key: getattr(row, c.key) for c in row.__table__.columns})
                for row in rows]
        lease_ids = {job.lease_id for job in jobs if job.lease_id is not None}
        leases = list(await session.scalars(select(HypermeshLease).where(
            HypermeshLease.tenant_id == device.tenant_id,
            HypermeshLease.device_id == device.id,
            HypermeshLease.id.in_(lease_ids),
        ).limit(100))) if lease_ids else []
        loaded = [_lease_from_row({c.key: getattr(row, c.key) for c in row.__table__.columns})
                  for row in leases]
    bucket = store.jobs.setdefault(device.tenant_id, {})
    for identity, job in list(bucket.items()):
        if job.device_id == device.id and job.status == "pending":
            del bucket[identity]
    bucket.update({job.id: job for job in jobs})
    store.leases.setdefault(device.tenant_id, {}).update({lease.id: lease for lease in loaded})


async def refresh_start_job(store, tenant, lease_id, *, private_model=None, device_id=None):
    """Read persisted completion independently of the replica that accepted it."""
    from hypermesh_service.persist import _job_from_row
    async with transaction(tenant) as session:
        query = select(HypermeshJob).where(
            HypermeshJob.tenant_id == tenant, HypermeshJob.lease_id == lease_id,
            HypermeshJob.kind == "lease_start",
        )
        if private_model is not None:
            target = private_model["target"]
            query = query.where(
                HypermeshJob.device_id == device_id,
                HypermeshJob.catalog_id == f"private-{uuid.UUID(private_model['validation_id']).hex}",
                HypermeshJob.source_ref == f"hmblob:{target['revision_id']}",
                HypermeshJob.file_hash == f"sha256:{target['file_sha256']}",
                HypermeshJob.size_bytes == target["size_bytes"],
                HypermeshJob.image_ref == target["runtime_image"],
                HypermeshJob.runtime == target["runtime"],
            )
        row = await session.scalar(query.order_by(HypermeshJob.created_at.desc(), HypermeshJob.id.desc()).limit(1))
        job = None if row is None else _job_from_row(
            {c.key: getattr(row, c.key) for c in row.__table__.columns})
    if job is not None:
        store.jobs.setdefault(tenant, {})[job.id] = job
    return job
