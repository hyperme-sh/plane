"""Authenticated model manifest, frozen certification result, owner activation.

Installer drives the workload while agent services remain inactive. SQL is the
authority; never use a replica's write-through cache for this transition.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, select
from sqlalchemy.exc import SQLAlchemyError

from controlplane_tenancy.db_session import get_session_maker
from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
from hypermesh_service.domain.models import placement_blocked
from hypermesh_service.models import (
    HypermeshCatalogEntry,
    HypermeshDevice,
    HypermeshHostRegistration,
    HypermeshJob,
    HypermeshLease,
    HypermeshOnboardingRun,
)
from hypermesh_service.envelope_band import DECODE_OUTSIDE, THERMAL_OUTSIDE, within_class_band
from hypermesh_service.host_onboarding import OnboardingCheck, SECRET, authenticated_snapshot
from hypermesh_service.host_registration import SETUP_CLIENTS, principal, owner
from hypermesh_service.internal_auth import require_internal_settle
from hypermesh_service.onboarding_program import certification_program
from hypermesh_service.site_auth import bearer_secret
from hypermesh_service.tenant import require_tenant_id

router = APIRouter(prefix="/hypermesh", tags=["host-certification-onboarding"])
SOURCE = re.compile(r"^(bartowski|TheBloke|QuantFactory|ggml-org|lmstudio-community|FyberLabs)/[A-Za-z0-9._-]+@[0-9a-f]{40}/[A-Za-z0-9._/-]+\.gguf$", re.I)
from hypermesh_service.runtime_images import runtime_image_ok, stored_image_to_wire


def source_ok(value):
    return isinstance(value, str) and len(value) <= 1024 and bool(SOURCE.fullmatch(value)) and all(
        part not in ("", ".", "..") for part in value.split("@", 1)[-1].split("/"))

def sha(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()

def headers(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Vary"] = "Authorization, X-Tenant-ID"

@asynccontextmanager
async def transaction(tenant_id):
    async with get_session_maker()() as session:
        try:
            await set_current_tenant_id_guc(session, tenant_id)
            yield session
            await session.commit()
        except SQLAlchemyError:
            await session.rollback()
            raise HTTPException(503, "Onboarding transaction unavailable; retry with the same run") from None
        except BaseException:
            await session.rollback()
            raise

def credential(request):
    secret = bearer_secret(request)
    if secret is None or SECRET.fullmatch(secret) is None:
        raise HTTPException(401, "Registered device credential required")
    from hypermesh_service.machine_identity import token_digest
    return require_tenant_id(request), token_digest(secret)

def inactive(device, snapshot, *, activation=False, retry=False, reboot_recovery=False, bronze_benchmark=False):
    held_for_reboot = reboot_recovery and getattr(device, "reboot_required", False)
    idle_bronze = bronze_benchmark and device.sell_state == "selling" and device.path_b_state != "green"
    if (not snapshot["class_available"] or (device.sell_state not in ("paused", "n/a") and not held_for_reboot and not idle_bronze)
            or device.path_b_state not in (("uncertified", "green", "suspended") if retry else ("uncertified", "green"))
            or device.loaded_instance_state != "none" or device.loaded_catalog_id
            or device.lab or placement_blocked(device)
            or snapshot["path_a_state"] not in (("accepted",) if activation else ("pending", "accepted"))):
        raise HTTPException(409, "Resolve intake, certification, hold or selling state before onboarding")

INACTIVE_TERMINAL_LEASE_STATUSES = ("ended", "failed", "cancelled", "expired")

async def no_jobs_or_leases(session, tenant_id, device_id):
    live = await session.scalar(select(HypermeshLease.id).where(
        HypermeshLease.tenant_id == tenant_id, HypermeshLease.device_id == device_id,
        HypermeshLease.status.notin_(INACTIVE_TERMINAL_LEASE_STATUSES),
    ).limit(1))
    if live is not None:
        raise HTTPException(409, "Wait for the active lease to end before running host measurements")
    job_kind = await session.scalar(select(HypermeshJob.kind).where(
        HypermeshJob.tenant_id == tenant_id, HypermeshJob.device_id == device_id,
        HypermeshJob.status == "pending",
        # An indefinite owner pause cannot start work. Leave it available for
        # the agent to acknowledge after activation. Timed pauses can resume.
        ~and_(
            HypermeshJob.kind == "sell_pause",
            HypermeshJob.until.is_(None),
            HypermeshJob.lease_id.is_(None),
        ),
    ).limit(1))
    if job_kind == "sell_pause":
        raise HTTPException(409, "A selling command is still queued. To keep the host paused, replace it with an indefinite pause, then retry measurements.")
    if job_kind is not None:
        raise HTTPException(409, f"Wait for the pending {job_kind} agent job to finish before running host measurements")

class SourceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_ref: str = Field(max_length=1024)

@router.put("/internal/onboarding-models/{catalog_id}")
async def configure_source(request: Request, catalog_id: str, body: SourceInput, response: Response):
    require_internal_settle(request)
    if not source_ok(body.source_ref):
        raise HTTPException(422, "Use an allowlisted immutable Hugging Face repo@commit/file.gguf")
    tid = require_tenant_id(request)
    headers(response)
    async with transaction(tid) as session:
        entry = await session.scalar(select(HypermeshCatalogEntry).where(
            HypermeshCatalogEntry.tenant_id == tid, HypermeshCatalogEntry.catalog_id == catalog_id,
        ).with_for_update())
        if entry is None:
            raise HTTPException(404, "Catalog not found")
        entry.onboarding_source_ref = body.source_ref
    return {"catalog_id": catalog_id, "configured": True}

class RunRequest(OnboardingCheck):
    run_id: uuid.UUID

class BoundRun(RunRequest):
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

def public_run(run, body):
    return {"protocol_version": 1, "nonce": body.nonce, "run_id": str(run.id),
            "tenant_id": str(run.tenant_id), "device_id": str(run.device_id),
            "request_id": str(run.registration_id), "manifest": stored_image_to_wire(run.manifest),
            "manifest_sha256": run.manifest_sha256, "state": run.state,
            "expires_at": run.expires_at.isoformat(), "selling_allowed": False}

def frozen_manifest(entry, program, device):
    if (entry is None or entry.class_id != device.class_id
            or device.class_id not in ("agx-large", "nx-volume")
            or not source_ok(entry.onboarding_source_ref)
            or entry.file_hash != program["file_hash"]
            or entry.runtime != "nvidia" or entry.format != "gguf"
            or not runtime_image_ok(entry.image_ref or "")
            or not isinstance(entry.size_bytes, int) or not 0 < entry.size_bytes <= 512 * 2**30
            or entry.advertised_context != program["context_tokens"]):
        raise HTTPException(409, "Configure matching reviewed model source, size, hash, runtime and context pins")
    return {**program, "image_digest": entry.image_ref,
            "source_ref": entry.onboarding_source_ref, "size_bytes": entry.size_bytes,
            "runtime": "nvidia", "backend": "cuda-jetson", "class_id": device.class_id,
            "full_context": True}

async def get_run(session, tid, body):
    run = await session.scalar(select(HypermeshOnboardingRun).where(
        HypermeshOnboardingRun.id == body.run_id, HypermeshOnboardingRun.tenant_id == tid,
        HypermeshOnboardingRun.device_id == body.device_id,
        HypermeshOnboardingRun.registration_id == body.request_id,
    ).with_for_update())
    if run is None:
        raise HTTPException(404, "Certification run not found")
    certification_only(run)
    if run.manifest_sha256 != body.manifest_sha256 or sha(run.manifest) != run.manifest_sha256:
        raise HTTPException(409, "Reviewed certification manifest changed")
    return run

def certification_only(run):
    if run.manifest.get("purpose") is not None:
        raise HTTPException(409, "Lab qualification cannot authorize host certification or activation")

def unexpired(run):
    expiry = run.expires_at
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=UTC)
    if expiry <= datetime.now(UTC):
        raise HTTPException(409, "Certification approval expired; prepare a fresh run")
    return expiry

def require_native_protocol(device):
    if getattr(device, 'required_certification_protocol', None):
        raise HTTPException(409, "Host requires automatic sustained certification")


@router.post("/agent/onboarding/certification/plan")
async def plan(request: Request, body: RunRequest, response: Response):
    headers(response)
    tid, digest = credential(request)
    async with transaction(tid) as session:
        device, current = await authenticated_snapshot(session, tid, digest, body)
        require_native_protocol(device)
        inactive(device, current, retry=True)
        class_id = device.class_id
    program = await certification_program(getattr(request.app.state, "program_client", None),
        tenant_id=tid, class_id=class_id, nonce=body.nonce)
    async with transaction(tid) as session:
        device, current = await authenticated_snapshot(session, tid, digest, body, lock=True)
        require_native_protocol(device)
        inactive(device, current, retry=True)
        await no_jobs_or_leases(session, tid, device.id)
        if device.class_id != class_id:
            raise HTTPException(409, "Hardware class changed")
        existing = await session.scalar(select(HypermeshOnboardingRun).where(
            HypermeshOnboardingRun.id == body.run_id, HypermeshOnboardingRun.tenant_id == tid,
        ).with_for_update())
        if existing is not None:
            certification_only(existing)
            if existing.device_id != device.id or existing.registration_id != body.request_id:
                raise HTTPException(409, "Run belongs to another installation")
            unexpired(existing)
            return public_run(existing, body)
        if device.path_b_state == "suspended":
            # A fresh plan may retry our own failed inactive run, never clear an
            # unrelated operator suspension or a newer certification outcome.
            failed = await session.scalar(select(HypermeshOnboardingRun).where(
                HypermeshOnboardingRun.tenant_id == tid,
                HypermeshOnboardingRun.device_id == device.id,
                HypermeshOnboardingRun.registration_id == body.request_id,
                HypermeshOnboardingRun.state == "failed",
                HypermeshOnboardingRun.completed_at == device.last_path_b_at,
                HypermeshOnboardingRun.approved_at.is_(None),
            ).limit(1))
            if failed is None:
                raise HTTPException(409, "Review unrelated suspension before onboarding retry")
        entry = await session.scalar(select(HypermeshCatalogEntry).where(
            HypermeshCatalogEntry.tenant_id == tid, HypermeshCatalogEntry.catalog_id == program["catalog_id"],
        ))
        manifest = frozen_manifest(entry, program, device)
        now = datetime.now(UTC)
        run = HypermeshOnboardingRun(id=body.run_id, tenant_id=tid, device_id=device.id,
            registration_id=body.request_id, manifest=manifest, manifest_sha256=sha(manifest),
            state="planned", created_at=now, expires_at=now+timedelta(hours=24))
        session.add(run)
        if device.path_b_state == "suspended":
            device.path_b_state = "uncertified"
        return public_run(run, body)

class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    host_image_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    file_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    image_ref: str = Field(max_length=256, serialization_alias="image_digest")
    sample_ms: int = Field(strict=True, gt=0, le=600000)
    tokens_per_second: float = Field(gt=0)
    thermal_c: float | None = None
    context_tokens: int = Field(strict=True, ge=512, le=131072)
    prompt_tokens: int = Field(strict=True, ge=496, le=131056)
    generated_tokens: int = Field(strict=True, ge=16, le=16)
    context_elapsed_ms: int = Field(strict=True, gt=0, le=180000)
    cleanup_complete: bool = Field(strict=True)
    tunnel_verified: bool = Field(strict=True)

class ResultRequest(BoundRun):
    evidence: Evidence

def evidence_band(manifest, evidence):
    if (not evidence.cleanup_complete or not evidence.tunnel_verified
            or evidence.file_hash != manifest["file_hash"]
            or evidence.image_ref != manifest["image_digest"]
            or evidence.context_tokens != manifest["context_tokens"]
            or evidence.prompt_tokens != manifest["context_tokens"] - 16
            or (manifest["thermal_c"] is not None and evidence.thermal_c is None)):
        return None
    return within_class_band(decode_tok_s=evidence.tokens_per_second,
        thermal_c=evidence.thermal_c, envelope=SimpleNamespace(
            decode_tok_s=manifest["decode_tok_s"], thermal_c=manifest["thermal_c"]))


def evidence_passes(manifest, evidence):
    verdict = evidence_band(manifest, evidence)
    return verdict is not None and verdict.ok

@router.post("/agent/onboarding/certification/result")
async def result(request: Request, body: ResultRequest, response: Response):
    headers(response)
    tid, digest = credential(request)
    async with transaction(tid) as session:
        device, current = await authenticated_snapshot(session, tid, digest, body, lock=True)
        require_native_protocol(device)
        run = await get_run(session, tid, body)
        evidence = body.evidence.model_dump(mode="json", by_alias=True)
        if run.state != "planned":
            if run.evidence != evidence:
                raise HTTPException(409, "Completed certification evidence is immutable; start a new run")
            return public_run(run, body)
        inactive(device, current)
        await no_jobs_or_leases(session, tid, device.id)
        unexpired(run)
        verdict = evidence_band(run.manifest, body.evidence)
        passed = verdict is not None and verdict.ok
        run.evidence = evidence
        run.state = "passed" if passed else "failed"
        run.completed_at = datetime.now(UTC)
        # Certification is not sell posture. Activation rechecks intake/owner.
        device.path_b_state = "green" if passed else "suspended"
        device.last_path_b_at = run.completed_at
        device.last_image_hash = body.evidence.host_image_hash
        return public_run(run, body)

class OwnerApproval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: uuid.UUID
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

@router.post("/host-onboarding/approve-activation")
async def approve(request: Request, body: OwnerApproval, response: Response):
    return await _approve(request, body, response, resume=False)

@router.post("/host-onboarding/approve-resume")
async def approve_resume(request: Request, body: OwnerApproval, response: Response):
    return await _approve(request, body, response, resume=True)

async def _approve(request, body, response, *, resume):
    headers(response)
    tid, claims = principal(request, SETUP_CLIENTS)
    async with transaction(tid) as session:
        org = await owner(session, tid, claims)
        run = await session.scalar(select(HypermeshOnboardingRun).where(
            HypermeshOnboardingRun.tenant_id == tid, HypermeshOnboardingRun.id == body.run_id,
        ).with_for_update())
        if run is None:
            raise HTTPException(404, "Certification run not found")
        certification_only(run)
        registration = await session.scalar(select(HypermeshHostRegistration).where(
            HypermeshHostRegistration.id == run.registration_id,
            HypermeshHostRegistration.tenant_id == tid,
        ))
        if (registration is None or registration.owner_sub != claims["sub"]
                or registration.host_org_id != org or registration.state != "completed"):
            raise HTTPException(403, "Original active owner approval required")
        if not resume:
            unexpired(run)
        if run.state != "passed" or body.manifest_sha256 != run.manifest_sha256:
            raise HTTPException(409, "A passed reviewed run is required")
        run.approved_by = claims["sub"]
        run.approved_at = datetime.now(UTC)
    return {"run_id": str(body.run_id), "manifest_sha256": body.manifest_sha256, "approved": True}

@router.post("/agent/onboarding/certification/activation")
async def activation(request: Request, body: BoundRun, response: Response):
    return await _activation(request, body, response, resume=False)

@router.post("/agent/onboarding/certification/resume")
async def resume_activation(request: Request, body: BoundRun, response: Response):
    return await _activation(request, body, response, resume=True)

async def _activation(request, body, response, *, resume):
    headers(response)
    tid, digest = credential(request)
    # Revalidate the authoritative program, outside the write transaction.
    async with transaction(tid) as session:
        device, current = await authenticated_snapshot(session, tid, digest, body)
        inactive(device, current)
        class_id = device.class_id
    program = await certification_program(getattr(request.app.state, "program_client", None),
        tenant_id=tid, class_id=class_id, nonce=body.nonce)
    async with transaction(tid) as session:
        device, current = await authenticated_snapshot(session, tid, digest, body, lock=True)
        inactive(device, current)
        await no_jobs_or_leases(session, tid, device.id)
        run = await get_run(session, tid, body)
        if not resume:
            unexpired(run)
        registration = await session.scalar(select(HypermeshHostRegistration).where(
            HypermeshHostRegistration.id == body.request_id, HypermeshHostRegistration.tenant_id == tid,
        ))
        if (registration is None or registration.state != "completed"
                or registration.device_id != device.id or not registration.decided_at
                or run.state != "passed" or device.path_b_state != "green"):
            raise HTTPException(409, "Passed certification and completed owner-approved registration required")
        # Enrollment consent is durable for initial paused startup. Browser login
        # expiry does not revoke it; authenticated_snapshot checks the device binding.
        # Maintenance resume retains its separate, fresh owner authorization.
        if resume:
            if not run.approved_at or run.approved_by != registration.owner_sub:
                raise HTTPException(409, "Fresh original-owner resume approval required")
            approved = run.approved_at
            if approved.tzinfo is None:
                approved = approved.replace(tzinfo=UTC)
            now = datetime.now(UTC)
            if not now - timedelta(minutes=10) <= approved <= now:
                raise HTTPException(409, "Fresh original-owner resume approval required")
            if run.completed_at is None:
                raise HTTPException(409, "Completed certification evidence required")
        # Membership/bans are checked again; device possession alone is not owner authority.
        membership = registration.request.get("_owner_membership") or {}
        org = await owner(session, tid,
            {"sub": registration.owner_sub, "email": membership.get("email", "")},
            expected_member_id=membership.get("id"))
        if org != registration.host_org_id:
            raise HTTPException(403, "Owner organization changed")
        entry = await session.scalar(select(HypermeshCatalogEntry).where(
            HypermeshCatalogEntry.tenant_id == tid, HypermeshCatalogEntry.catalog_id == program["catalog_id"],
        ))
        if frozen_manifest(entry, program, device) != run.manifest:
            raise HTTPException(409, "Program or model pins changed; certify a fresh reviewed run")
        if not evidence_passes(run.manifest, Evidence.model_validate(stored_image_to_wire(run.evidence))):
            raise HTTPException(409, "Certification evidence is incomplete")
        await reconcile_reviewed_intake(session, tid, device, current, body.request_id)
        if current["path_a_state"] == "pending":
            await reconcile_known_intake(session, registration, device, current, run)
        inactive(device, current, activation=True)
        expiry = datetime.now(UTC) + timedelta(minutes=2)
        if not resume:
            expiry = min(unexpired(run), expiry)
        return {**public_run(run, body), "activation_allowed": True, "maintenance_resume": resume,
                "permit_expires_at": expiry.isoformat()}


async def reconcile_reviewed_intake(session, tid, device, snapshot, registration_id):
    """Honor an existing operator benchmark approval for this exact installation."""
    if snapshot["path_a_state"] != "pending":
        return
    from hypermesh_service.lab_qualification import PURPOSE, accept_reviewed_intake
    reviewed = await session.scalar(select(HypermeshOnboardingRun).where(
        HypermeshOnboardingRun.tenant_id == tid,
        HypermeshOnboardingRun.device_id == device.id,
        HypermeshOnboardingRun.registration_id == registration_id,
        HypermeshOnboardingRun.state == "passed",
        HypermeshOnboardingRun.approved_at.is_not(None),
        HypermeshOnboardingRun.manifest["purpose"].as_string() == PURPOSE,
    ).order_by(HypermeshOnboardingRun.approved_at.desc(), HypermeshOnboardingRun.id.desc()).limit(1))
    if reviewed is not None:
        accept_reviewed_intake(device, reviewed)
        snapshot["path_a_state"] = (device.path_a or {}).get("intake_result")

async def reconcile_known_intake(session, registration, device, snapshot, run):
    """Reuse a reviewed hardware configuration after this installation passes its own run."""
    from hypermesh_service.host_registration import HardwareReport
    from hypermesh_service.lab_qualification import PURPOSE
    from pydantic import ValidationError

    intake = device.path_a or {}
    if (intake.get("intake_result") != "pending"
            or intake.get("identity") != str(registration.id)
            or registration.request.get("class_id") != device.class_id):
        return
    try:
        hardware = HardwareReport.model_validate(registration.request.get("hardware"))
    except ValidationError:
        return
    # Installers may send placeholders when discovery could not identify a
    # processor or accelerator. Matching two placeholders proves nothing.
    if (hardware.architecture != "arm64" or hardware.cpu.casefold() in {"unknown", "arm64 processor"}
            or hardware.gpu.casefold() in {"unknown", "cuda-jetson accelerator"}
            or hardware.model_memory_bytes > hardware.system_memory_bytes):
        return
    reference = HypermeshOnboardingRun
    enrollment = HypermeshHostRegistration
    # Match the immutable report and the benchmark workload. A class label alone
    # cannot identify a new architecture, memory configuration or runtime.
    statement = select(reference.id).join(enrollment, enrollment.id == reference.registration_id).where(
        reference.tenant_id == device.tenant_id, enrollment.tenant_id == device.tenant_id,
        enrollment.device_id == reference.device_id, enrollment.state == "completed",
        enrollment.request["class_id"].as_string() == device.class_id,
        reference.state == "passed", reference.approved_at.is_not(None),
        reference.approved_by.is_not(None), reference.manifest["purpose"].as_string() == PURPOSE,
    )
    report = enrollment.request["hardware"]
    for key in ("profile", "architecture", "cpu", "gpu"):
        statement = statement.where(report[key].as_string() == getattr(hardware, key))
    # The Jetson installer reports currently free UMA bytes as model memory.
    # Installed capacity stays exact. Apply the host's existing 15% allowance
    # to that transient observation, using integer arithmetic at the boundary.
    from sqlalchemy import BigInteger, cast, Numeric
    memory = cast(report["model_memory_bytes"].as_string(), Numeric)
    statement = statement.where(
        cast(report["system_memory_bytes"].as_string(), BigInteger) == hardware.system_memory_bytes,
        memory * 85 <= hardware.model_memory_bytes * 100,
        memory * 115 >= hardware.model_memory_bytes * 100,
    )
    for key in ("class_id", "suite_id", "catalog_id", "file_hash", "image_digest", "backend", "runtime"):
        statement = statement.where(reference.manifest[key].as_string() == run.manifest[key])
    statement = statement.where(reference.manifest["context_tokens"].as_integer() == run.manifest["context_tokens"])
    reference_id = await session.scalar(statement.order_by(reference.approved_at.desc(), reference.id).limit(1))
    if reference_id is not None:
        device.path_a = {**intake, "intake_result": "accepted", "certification_run_id": str(run.id),
                         "reference_run_id": str(reference_id), "evidence_sha256": sha(run.evidence)}
        snapshot["path_a_state"] = "accepted"
