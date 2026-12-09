"""Private lab orchestration. Static detection cannot authorize renter delivery."""

import asyncio
import json
import os
import uuid
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta

from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import and_, func, or_, select, text

from hypermesh_service.recertification import certification_current
from hypermesh_service.domain.models import AgentJob, CertJob, JobKind, JobStatus
from hypermesh_service.models import (
    HypermeshDevice,
    HypermeshDeviceHealth,
    HypermeshJob,
    HypermeshLease,
    HypermeshModelValidation,
)
from hypermesh_service.private_models.admission_client import accepted, admission_client
from hypermesh_service.private_models.admission_contracts import (
    AdmissionCreate,
    AdmissionTarget,
    SandboxEvidence,
    authority_payload,
    authority_target_hash,
    canonical_hash,
)
from hypermesh_service.private_models.database import transaction
from hypermesh_service.private_models.routes import (
    get_active_tenant_role_member,
    owned_revision,
    principal,
)
from hypermesh_service.private_models.runtime_profiles import profile_by_id, profiles
from hypermesh_service.private_models.scan_contracts import InspectionResult, scan_state

from hypermesh_service.domain.models import placement_blocked

router = APIRouter(
    prefix="/hypermesh/private-models", tags=["private-model-validation"]
)
LAB_LIFETIME = timedelta(hours=8)


def enabled():
    if os.environ.get("HYPERMESH_MODEL_LAB_ENABLED") != "1":
        raise HTTPException(503, "Private model lab validation is unavailable")


async def owner_active(session, tenant, subject):
    if (
        await get_active_tenant_role_member(
            session, tenant, keycloak_sub=subject, role="renter"
        )
        is None
    ):
        raise HTTPException(403, "An active model-owner renter membership is required")


def frozen_target(row, profile):
    if row.state != "sealed" or scan_state(row) != "clean":
        raise HTTPException(409, "All sealed files require current clean scan evidence")
    try:
        report = InspectionResult.model_validate(row.inspection or {})
    except ValidationError:
        raise HTTPException(409, "Complete static inspection is required") from None
    if (
        report.status != "detected"
        or report.format != "gguf"
        or len(report.files) != 1
        or len(row.sealed_files or []) != 1
        or report.architecture not in profile.architectures
        or report.context_length is None
        or profile.configuration.context_tokens > report.context_length
    ):
        raise HTTPException(
            409, "This revision is unsupported by the reviewed runtime profile"
        )
    if report.license_metadata is not None and report.license_metadata.strip().casefold() != row.license.strip().casefold():
        raise HTTPException(409, "Inspected license conflicts with the declared license")
    file = report.files[0]
    sealed = row.sealed_files[0]
    if (
        file.sha256 != sealed["expected_sha256"]
        or file.version_id != sealed["version_id"]
        or file.etag != sealed["etag"]
        or file.size_bytes != row.size_bytes
    ):
        raise HTTPException(409, "Inspection no longer matches the sealed revision")
    return AdmissionTarget(
        revision_id=row.id,
        owner_sub=row.owner_sub,
        format="gguf",
        class_id=profile.class_id,
        backend=profile.backend,
        runtime=profile.runtime,
        runtime_image=profile.image_ref,
        configuration=profile.configuration,
        configuration_sha256=canonical_hash(profile.configuration.model_dump()),
        manifest_sha256=canonical_hash({"files": row.sealed_files}),
        inspection_sha256=canonical_hash(row.inspection),
        file_sha256=file.sha256,
        size_bytes=file.size_bytes,
        license=row.license,
    ).model_dump(mode="json")


async def no_work(session, tenant, device):
    from hypermesh_service.leases import PROVISIONAL_CLAIM_SECONDS

    live = await session.scalar(
        select(HypermeshLease.id)
        .where(
            HypermeshLease.tenant_id == tenant,
            HypermeshLease.device_id == device,
            # An unpaid offer is not work, except the short-lived provisional
            # claim a lease takes on this host before its payment and contract
            # calls. A payment that settles on a reserved lab host is refunded.
            or_(
                HypermeshLease.status.notin_(
                    ("offered", "ended", "failed", "cancelled", "expired", "refunded")
                ),
                and_(
                    HypermeshLease.status == "offered",
                    HypermeshLease.billing_record_id.is_(None),
                    HypermeshLease.created_at
                    > func.now() - timedelta(seconds=PROVISIONAL_CLAIM_SECONDS),
                ),
            ),
        )
        .limit(1)
    )
    job = await session.scalar(
        select(HypermeshJob.id)
        .where(
            HypermeshJob.tenant_id == tenant,
            HypermeshJob.device_id == device,
            HypermeshJob.status == "pending",
        )
        .limit(1)
    )
    if live or job:
        raise HTTPException(409, "Lab host has another lease or job")


def trusted_lab_ids(tenant):
    # Deployment-controlled IDs; host registration and telemetry confer no trust.
    raw = os.environ.get("HYPERMESH_MODEL_TRUSTED_LABS", "{}")
    try:
        if len(raw) > 32768:
            raise ValueError()
        groups = json.loads(raw)
        if not isinstance(groups, dict) or len(groups) > 64:
            raise ValueError()
        ids = groups.get(str(tenant), [])
        if not isinstance(ids, list) or len(ids) > 64:
            raise ValueError()
        return {uuid.UUID(value) for value in ids}
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(503, "Private lab trust configuration is invalid") from None


def lab_ready(device, target, *, already_claimed=False):
    now = datetime.now(UTC)
    if (
        device is None
        or device.id not in trusted_lab_ids(device.tenant_id)
        or not device.lab
        or not device.enrolled
        or device.archived_at is not None
        or device.host_type != "model"
        or placement_blocked(device, already_claimed=already_claimed)
        or device.class_id != target["class_id"]
        or device.path_b_state != "green"
        or not certification_current(device)
        or device.path_a.get("intake_result") != "accepted"
        or device.last_heartbeat_at is None
        or device.last_heartbeat_at < now - timedelta(seconds=90)
    ):
        raise HTTPException(409, "Assigned lab host is no longer ready for this target")


async def ensure_disk(session, tenant, device, size):
    from hypermesh_service.lab_pull_disk import lab_pull_skip_reason

    health = await session.scalar(
        select(HypermeshDeviceHealth).where(
            HypermeshDeviceHealth.tenant_id == tenant,
            HypermeshDeviceHealth.device_id == device,
        )
    )
    # Health is re-read, never a catalog or browser estimate.
    if health is None or health.received_at < datetime.now(UTC) - timedelta(seconds=90):
        raise HTTPException(409, "Fresh lab host disk capacity is unknown")
    if (
        lab_pull_skip_reason(
            disk_free_bytes=health.disk_free_bytes,
            model_cache_evictable_bytes=health.model_cache_evictable_bytes,
            model_size_bytes=size,
        )
        is not None
    ):
        raise HTTPException(
            409, "Fresh lab host disk capacity is insufficient or unknown"
        )


def view(row):
    return {
        "validation_id": row.id,
        "revision_id": row.revision_id,
        "profile_id": row.profile_id,
        "target": row.target,
        "target_sha256": row.target_sha256,
        "lab_job_id": row.lab_job_id,
        "lab_device_id": row.lab_device_id,
        "state": (
            "expired"
            if row.state == "planned" and row.expires_at <= datetime.now(UTC)
            else row.state
        ),
        "created_at": row.created_at,
        "expires_at": row.expires_at,
    }


async def authority(client, row, *, missing_ok=False):
    response = await client.get(str(row.id))
    if missing_ok and response.status_code == 404:
        return None
    state = await accepted(response)
    if (
        state.get("admission_id") != str(row.id)
        or state.get("target") != authority_payload(row.target)
        or state.get("target_sha256") != row.target_sha256
        or state.get("lab_job_id") != str(row.lab_job_id)
        or state.get("lab_device_id") != str(row.lab_device_id)
    ):
        raise HTTPException(
            409, "Admission authority scope no longer matches the assigned target"
        )
    return state


async def ensure_authority(client, row):
    await accepted(
        await client.post(
            "",
            json=AdmissionCreate(
                admission_id=row.id,
                target=AdmissionTarget.model_validate(row.target),
                lab_job_id=row.lab_job_id,
                lab_device_id=row.lab_device_id,
            ).model_dump(mode="json", by_alias=True),
        )
    )
    return await authority(client, row)


async def register_assignment(session, tenant, row):
    try:
        async with admission_client(tenant) as client:
            await ensure_authority(client, row)
    except HTTPException as exc:
        if exc.status_code == 409:
            # The assignment was committed before the remote hop. Persist its
            # terminal rejection before returning, so the lab is released now.
            await set_current_tenant_id_guc(session, tenant)
            row.state = "expired"
            row.evidence = {"reason": "admission_authority_rejected"}
            await session.commit()
        raise


class ValidationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: uuid.UUID
    profile_id: str = Field(min_length=1, max_length=64)


@router.get("/runtime-profiles")
async def available_profiles(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    tenant, subject = await asyncio.to_thread(principal, request)
    async with transaction(tenant) as session:
        await owner_active(session, tenant, subject)
    return [profile.model_dump() for profile in profiles()]


@router.post("/{revision_id}/validations")
async def create(
    request: Request, response: Response, revision_id: uuid.UUID, body: ValidationCreate
):
    enabled()
    response.headers["Cache-Control"] = "no-store"
    tenant, subject = await asyncio.to_thread(principal, request)
    async with transaction(tenant, release=True) as session:
        await owner_active(session, tenant, subject)
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"private-validation:{tenant}"},
        )
        existing = await session.scalar(
            select(HypermeshModelValidation)
            .where(
                HypermeshModelValidation.tenant_id == tenant,
                HypermeshModelValidation.owner_sub == subject,
                HypermeshModelValidation.request_id == body.request_id,
            )
            .with_for_update()
        )
        if existing is not None:
            if (
                existing.revision_id != revision_id
                or existing.profile_id != body.profile_id
            ):
                raise HTTPException(
                    409, "Validation request already binds another target"
                )
            if existing.state == "planned" and existing.expires_at > datetime.now(UTC):
                await session.commit()
                await register_assignment(session, tenant, existing)
            return view(existing)
        revision = await owned_revision(session, tenant, subject, revision_id)
        from hypermesh_service.private_models.retention import require_new_use
        await require_new_use(session, tenant, revision)
        target = frozen_target(revision, profile_by_id(body.profile_id))
        count = await session.scalar(
            select(func.count())
            .select_from(HypermeshModelValidation)
            .where(
                HypermeshModelValidation.tenant_id == tenant,
                HypermeshModelValidation.owner_sub == subject,
            )
        )
        if count >= 100:
            raise HTTPException(
                409, "Retained validation limit reached; contact support"
            )
        active = list(
            await session.scalars(
                select(HypermeshModelValidation).where(
                    HypermeshModelValidation.tenant_id == tenant,
                    HypermeshModelValidation.state == "planned",
                    HypermeshModelValidation.expires_at > datetime.now(UTC),
                )
            )
        )
        for live in active:
            if (
                live.owner_sub == subject
                and live.revision_id == revision_id
                and live.profile_id == body.profile_id
            ):
                raise HTTPException(
                    409,
                    "This target already has an active validation; use its recorded request ID",
                )
        if sum(live.owner_sub == subject for live in active) >= 2 or len(active) >= 16:
            raise HTTPException(
                409,
                "Active lab reservation limit reached; wait for existing validation",
            )
        candidates = await session.scalars(
            select(HypermeshDevice)
            .where(
                HypermeshDevice.tenant_id == tenant,
                HypermeshDevice.lab.is_(True),
                HypermeshDevice.id.in_(trusted_lab_ids(tenant)),
                HypermeshDevice.class_id == target["class_id"],
            )
            .order_by(HypermeshDevice.created_at)
            .with_for_update(skip_locked=True)
        )
        chosen = None
        for device in candidates:
            busy = await session.scalar(
                select(HypermeshModelValidation.id)
                .where(
                    HypermeshModelValidation.tenant_id == tenant,
                    HypermeshModelValidation.lab_device_id == device.id,
                    HypermeshModelValidation.state == "planned",
                    HypermeshModelValidation.expires_at > datetime.now(UTC),
                )
                .limit(1)
            )
            if busy:
                continue
            try:
                lab_ready(device, target)
                await no_work(session, tenant, device.id)
                await ensure_disk(session, tenant, device.id, target["size_bytes"])
            except HTTPException as exc:
                if exc.status_code == 409:
                    continue
                raise
            chosen = device
            break
        if chosen is None:
            raise HTTPException(
                409, "No compatible ready lab host with fresh disk capacity"
            )
        now = datetime.now(UTC)
        row = HypermeshModelValidation(
            id=uuid.uuid4(),
            tenant_id=tenant,
            owner_sub=subject,
            revision_id=revision_id,
            request_id=body.request_id,
            profile_id=body.profile_id,
            target=target,
            target_sha256=authority_target_hash(target),
            lab_job_id=uuid.uuid4(),
            lab_device_id=chosen.id,
            state="planned",
            evidence=None,
            created_at=now,
            expires_at=now + LAB_LIFETIME,
        )
        # Commit assignment before the remote hop. Retries recover this same
        # device/job/target if the authority or the response is temporarily lost.
        session.add(row)
        await session.commit()
        await register_assignment(session, tenant, row)
        return view(row)


@router.get("/{revision_id}/validations")
async def list_validations(
    request: Request, response: Response, revision_id: uuid.UUID
):
    response.headers["Cache-Control"] = "no-store"
    tenant, subject = await asyncio.to_thread(principal, request)
    async with transaction(tenant, release=True) as session:
        await owner_active(session, tenant, subject)
        await owned_revision(session, tenant, subject, revision_id, lock=False)
        rows = list(
            await session.scalars(
                select(HypermeshModelValidation)
                .where(
                    HypermeshModelValidation.tenant_id == tenant,
                    HypermeshModelValidation.revision_id == revision_id,
                    HypermeshModelValidation.owner_sub == subject,
                )
                .order_by(HypermeshModelValidation.created_at.desc())
                .limit(100)
            )
        )
        # Detach the bounded read before commit; remote calls hold no DB
        # connection or revision lock, including under request middleware.
        for row in rows:
            session.expunge(row)
    def local_rejection(row):
        return view(row)["state"] == "expired" and (row.evidence or {}).get("reason") == "admission_authority_rejected"

    async with AsyncExitStack() as stack:
        # Rows that resolve locally never need the authority; only open its
        # client (which requires configuration) when a remote lookup is due.
        client = (
            await stack.enter_async_context(admission_client(tenant))
            if not all(local_rejection(row) for row in rows)
            else None
        )
        semaphore = asyncio.Semaphore(8)

        async def render(row):
            item = view(row)
            if local_rejection(row):
                reason = (row.evidence or {}).get(
                    "reason", "lab_assignment_expired"
                )
                item["admission"] = {"status": "rejected", "reason": reason}
            else:
                async with semaphore:
                    # An assignment that expired or was revoked locally before its
                    # evidence arrived may never have been registered there (for
                    # example after an authority outage), so no remote record is
                    # expected.
                    expired_unreported = item["state"] in {"expired", "revoked"} and row.evidence is None
                    remote = await authority(client, row, missing_ok=expired_unreported)
                    if remote is None:
                        item["admission"] = {"status": "rejected", "reason": f"lab_assignment_{item['state']}"}
                        return item
                    item["admission"] = {key: remote[key] for key in ("status", "reason", "target_sha256", "evidence") if key in remote}
                    # Remote evidence is not a locally reconciled report.
                    if item["state"] in {"planned", "expired"} and item["admission"].get("evidence") is not None:
                        item["recovery_pending"] = True
            return item

        try:
            async with asyncio.timeout(30):
                return await asyncio.gather(*(render(row) for row in rows))
        except TimeoutError:
            raise HTTPException(
                503, "Validation history is temporarily unavailable"
            ) from None

class EvidenceRecoveryPending(HTTPException):
    def __init__(self):
        super().__init__(409, "Private lab evidence awaits local recovery")


async def require_sandboxing(tenant, row):
    async with admission_client(tenant) as client:
        remote = await ensure_authority(client, row)
    if remote.get("status") in {"hold", "failed", "allowed", "denied"} and remote.get("evidence") is not None:
        raise EvidenceRecoveryPending()
    if remote.get("status") != "sandboxing":
        raise HTTPException(409, "Private lab admission is no longer sandboxing")


class AssignmentExpired(HTTPException):
    def __init__(self):
        super().__init__(409, "Private lab assignment expired")


def assignment_closure(exc):
    return "expired" if isinstance(exc, AssignmentExpired) else "revoked"


async def assigned(session, tenant, row, device, *, check_authority=True):
    if row.state == "planned" and row.expires_at <= datetime.now(UTC):
        raise AssignmentExpired()
    if row.state != "planned":
        raise HTTPException(409, "Private lab job is completed, revoked or expired")
    revision = await owned_revision(session, tenant, row.owner_sub, row.revision_id)
    await owner_active(session, tenant, row.owner_sub)
    profile = profile_by_id(row.profile_id)
    if (
        frozen_target(revision, profile) != row.target
        or authority_target_hash(row.target) != row.target_sha256
    ):
        raise HTTPException(409, "Private lab runtime or revision binding changed")
    lab_ready(device, row.target, already_claimed=True)
    await no_work(session, tenant, device.id)
    await ensure_disk(session, tenant, device.id, row.target["size_bytes"])
    if check_authority:
        await require_sandboxing(tenant, row)
    return revision


def workload(row):
    target = row.target
    return AgentJob(
        job_id=row.lab_job_id,
        device_id=row.lab_device_id,
        kind=JobKind.PATH_B,
        suite_id="pack-v1",
        catalog_id=f"private-{row.id.hex}",
        source_ref=f"hmblob:{row.revision_id}",
        image_ref=target["runtime_image"],
        file_hash=f"sha256:{target['file_sha256']}",
        size_bytes=target["size_bytes"],
        backend=target["backend"],
        runtime=target["runtime"],
        model_configuration=target["configuration"],
        model_configuration_sha256=target["configuration_sha256"],
    )


async def next_lab_job(device):
    if os.environ.get("HYPERMESH_MODEL_LAB_ENABLED") != "1":
        return None
    async with transaction(device.tenant_id, release=True) as session:
        row = await session.scalar(
            select(HypermeshModelValidation)
            .where(
                HypermeshModelValidation.tenant_id == device.tenant_id,
                HypermeshModelValidation.lab_device_id == device.id,
                HypermeshModelValidation.state == "planned",
                HypermeshModelValidation.expires_at > datetime.now(UTC),
            )
            .order_by(HypermeshModelValidation.created_at)
            .with_for_update()
        )
        if row is None:
            return None
        actual = await session.get(HypermeshDevice, device.id, with_for_update=True, populate_existing=True)
        try:
            await assigned(session, device.tenant_id, row, actual, check_authority=False)
        except EvidenceRecoveryPending:
            return None
        except HTTPException as exc:
            if exc.status_code not in (403, 409):
                raise
            row.state = assignment_closure(exc)
            return None
        session.expunge(row)
    try:
        await require_sandboxing(device.tenant_id, row)
    except EvidenceRecoveryPending:
        return None
    except HTTPException as exc:
        if exc.status_code not in (403, 409):
            raise
        async with transaction(device.tenant_id) as session:
            current = await session.get(HypermeshModelValidation, row.id, with_for_update=True, populate_existing=True)
            if current is not None and current.state == "planned":
                current.state = assignment_closure(exc)
        return None
    async with transaction(device.tenant_id) as session:
        current = await session.get(HypermeshModelValidation, row.id, with_for_update=True, populate_existing=True)
        actual = await session.get(HypermeshDevice, device.id, with_for_update=True, populate_existing=True)
        if current is None:
            return None
        try:
            await assigned(session, device.tenant_id, current, actual, check_authority=False)
            if current.target != row.target or current.target_sha256 != row.target_sha256:
                raise HTTPException(409, "Assignment changed while checking authority")
        except HTTPException as exc:
            if exc.status_code not in (403, 409):
                raise
            if current.state == "planned":
                current.state = assignment_closure(exc)
            return None
        return workload(current)


async def lab_result(request, job_id, body):
    if os.environ.get("HYPERMESH_MODEL_LAB_ENABLED") != "1":
        return None
    from hypermesh_service.interfaces.api.routes import _require_device_auth, _store
    from hypermesh_service.tenant import require_tenant_id

    tenant = require_tenant_id(request)
    device = await _require_device_auth(request, _store(request), body.device_id)
    def completed(row):
        passed = bool(body.passed and body.egress_ok is True and body.egress_reason)
        return CertJob(
            id=row.lab_job_id, tenant_id=tenant, device_id=row.lab_device_id,
            kind=JobKind.PATH_B, status=JobStatus.PASSED if passed else JobStatus.FAILED,
            created_at=row.created_at, completed_at=datetime.now(UTC), image_hash=body.image_hash,
        )

    async with transaction(tenant, release=True) as session:
        row = await session.scalar(select(HypermeshModelValidation).where(
            HypermeshModelValidation.tenant_id == tenant,
            HypermeshModelValidation.lab_job_id == job_id,
        ).with_for_update())
        if row is None:
            return None
        if row.lab_device_id != device.id or (body.device_id and body.device_id != device.id):
            raise HTTPException(403, "Private lab job belongs to another host")
        target = row.target
        if (body.passed or body.image_hash is not None) and body.image_hash not in (
            target["file_sha256"], "sha256:" + target["file_sha256"],
        ):
            raise HTTPException(409, "Private lab result content hash differs")
        evidence = SandboxEvidence(
            target_sha256=row.target_sha256, lab_job_id=row.lab_job_id,
            lab_device_id=row.lab_device_id, observed_class_id=device.class_id,
            file_sha256=target["file_sha256"], backend=target["backend"],
            runtime_image=target["runtime_image"],
            configuration_sha256=target["configuration_sha256"],
            soak_passed=body.passed, egress_ok=body.egress_ok, egress_reason=body.egress_reason,
        ).model_dump(mode="json")
        if row.evidence is not None:
            if row.evidence != evidence:
                raise HTTPException(409, "Private lab evidence already recorded")
            return completed(row)
        await owner_active(session, tenant, row.owner_sub)
        session.expunge(row)

    async def current_assignment(session):
        current = await session.get(HypermeshModelValidation, row.id, with_for_update=True, populate_existing=True)
        if (current is None or current.tenant_id != tenant
                or current.lab_job_id != row.lab_job_id or current.lab_device_id != row.lab_device_id
                or current.owner_sub != row.owner_sub or current.revision_id != row.revision_id
                or current.target != row.target or current.target_sha256 != row.target_sha256):
            raise HTTPException(409, "Private lab assignment changed while reporting")
        if current.evidence is not None and current.evidence != evidence:
            raise HTTPException(409, "Private lab evidence already recorded")
        return current

    # Recover a previously committed exact result, including after expiry.
    # No SQL connection or assignment lock is held during either remote hop.
    async with admission_client(tenant) as client:
        state = await authority(client, row)
        if state.get("evidence") is not None:
            if state["evidence"] != authority_payload(evidence):
                raise HTTPException(409, "Private lab evidence already recorded")
        else:
            async with transaction(tenant, release=True) as session:
                current = await current_assignment(session)
                if current.evidence is not None:
                    return completed(current)
                actual = await session.get(HypermeshDevice, device.id, with_for_update=True, populate_existing=True)
                await assigned(session, tenant, current, actual, check_authority=False)
            state = await accepted(await client.post(f"{row.id}/sandbox", json=authority_payload(evidence)))
        if state.get("target_sha256") != row.target_sha256 or state.get("evidence") != authority_payload(evidence):
            raise HTTPException(503, "Private admission evidence was not acknowledged")

    # The evidence round trip released every lock; confirm the host credential
    # is still valid before the result is persisted as the lab's report.
    try:
        refreshed = await _require_device_auth(request, _store(request), device.id)
        if refreshed.id != device.id:
            raise HTTPException(403, "Device credential changed while recording lab evidence")
    except HTTPException as exc:
        if exc.status_code in (401, 403, 410):
            # The authority already holds this evidence. Close the local
            # assignment so a replacement credential cannot recover it and
            # history cannot report it as completed.
            async with transaction(tenant) as session:
                stale = await session.get(
                    HypermeshModelValidation, row.id, with_for_update=True, populate_existing=True
                )
                if stale is not None and stale.evidence is None and stale.state in ("planned", "expired"):
                    stale.state = "revoked"
                    await session.commit()
        raise
    async with transaction(tenant) as session:
        current = await current_assignment(session)
        if current.evidence is not None:
            return completed(current)
        # Recovering historical evidence never revives an explicitly closed
        # assignment, a removed owner, or a changed model/runtime scope.
        if current.state not in ("planned", "expired"):
            raise HTTPException(409, "Private lab assignment was revoked")
        if current.lab_device_id not in trusted_lab_ids(tenant):
            # Lost-ack recovery must not bypass an explicit trust removal even
            # when the host has not polled since the operator changed trust.
            current.state = "revoked"
            await session.commit()
            raise HTTPException(409, "Private lab trust was revoked")
        actual = await session.get(HypermeshDevice, current.lab_device_id, with_for_update=True, populate_existing=True)
        try:
            lab_ready(actual, current.target, already_claimed=True)
            await no_work(session, tenant, actual.id)
        except HTTPException:
            current.state = "revoked"
            await session.commit()
            raise
        await owner_active(session, tenant, current.owner_sub)
        revision = await owned_revision(session, tenant, current.owner_sub, current.revision_id)
        if frozen_target(revision, profile_by_id(current.profile_id)) != current.target:
            raise HTTPException(409, "Private lab runtime or revision binding changed")
        current.evidence = evidence
        current.state = "reported"
        return completed(current)
