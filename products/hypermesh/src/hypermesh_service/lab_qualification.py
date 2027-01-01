"""Shape-authorized first baseline measurements for registered hosts."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import statistics
import uuid
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, func, or_

from hypermesh_service import onboarding_certification as cert
from hypermesh_service.site_auth import bearer_secret
from hypermesh_service.tenant import require_tenant_id
from hypermesh_service.program_client import HttpProgramClient
from hypermesh_service.onboarding_program import certification_program

PURPOSE = "lab-qualification-v1"
router = APIRouter(prefix="/hypermesh", tags=["lab-qualification"])


def operator(request):
    from api.domain.operator.claims import permissions_from_claims, program_may_edit_suite
    from controlplane_identity.security.tenant_session_jwt import try_decode_tenant_session_jwt
    secret = bearer_secret(request)
    if not secret:
        raise HTTPException(401, "Program operator required")
    claims = try_decode_tenant_session_jwt(secret)
    if claims is None or not program_may_edit_suite(permissions_from_claims(claims)):
        # Generic API keys may request arbitrary scope strings. They do not
        # establish independent program review or lab publication authority.
        raise HTTPException(403, "operator:program required")
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject or len(subject) > 512:
        raise HTTPException(403, "Bound operator subject required")
    return require_tenant_id(request), subject


def lab_run(run):
    if run is None or run.manifest.get("purpose") != PURPOSE:
        raise HTTPException(404, "Qualification run not found")
    return run


def public(run, body):
    return {**cert.public_run(run, body), "purpose": PURPOSE, "repetitions": 3}


def qualification_manifest(entry, device, run_id, suite_id, subject):
    if (not re.fullmatch(r"sha256:[a-f0-9]{64}", entry.file_hash or "")
            or type(entry.advertised_context) is not int or not 512 <= entry.advertised_context <= 131072):
        raise HTTPException(409, "Configure a reviewed model hash and context before qualification")
    program = {"suite_id": suite_id, "catalog_id": entry.catalog_id,
        "file_hash": entry.file_hash, "context_tokens": entry.advertised_context,
        "decode_tok_s": 0, "thermal_c": None}
    manifest = cert.frozen_manifest(entry, program, device)
    manifest.update(purpose=PURPOSE, repetitions=3, authorized_by=subject, quant=entry.quant, host_name=device.host_name,
        measurement_ids=[hashlib.sha256(f"{run_id}:{i}".encode()).hexdigest() for i in range(3)])
    manifest.update(hardware_shape_signature=device.hardware_shape_signature,
                    environment_hash=device.observed_environment_hash)
    return manifest


async def resume_reference_publication(session, request, tenant, device, registration_id, *, protocol=None):
    measurement_protocol = cert.HypermeshOnboardingRun.manifest["measurement_protocol"].as_string()
    protocol_filter = measurement_protocol.is_(None) if protocol is None else measurement_protocol == protocol
    model = cert.HypermeshOnboardingRun
    run = await session.scalar(select(model).where(
        model.tenant_id == tenant, model.device_id == device.id,
        model.registration_id == registration_id, model.state == "passed",
        model.approved_at.is_(None), model.manifest["purpose"].as_string() == PURPOSE,
        protocol_filter,
        model.manifest["hardware_shape_signature"].as_string() == device.hardware_shape_signature,
        model.manifest["environment_hash"].as_string() == device.observed_environment_hash,
    ).order_by(model.completed_at.desc(), model.id.desc()).limit(1).with_for_update())
    if run is not None and not stale_measurements(run, datetime.now(UTC)):
        await reconcile_reference(session, request, device, run)


@router.post("/agent/onboarding/qualification/next")
async def next_step(request: Request, body: cert.RunRequest, response: Response):
    """Choose a first-baseline run only after a successful authoritative empty read."""
    cert.headers(response)
    tid, digest = cert.credential(request)
    async with cert.transaction(tid) as session:
        device, snapshot = await cert.authenticated_snapshot(session, tid, digest, body, lock=True)
        cert.inactive(device, snapshot, retry=True)
        await cert.no_jobs_or_leases(session, tid, device.id)
        if getattr(device, "hardware_shape_signature", None):
            await resume_reference_publication(session, request, tid, device, body.request_id)
        program = await certification_program(getattr(request.app.state, "program_client", None),
            tenant_id=tid, class_id=device.class_id, nonce=body.nonce, allow_missing=True)
        result = {"protocol_version": 1, "nonce": body.nonce, "tenant_id": str(tid),
            "device_id": str(device.id), "request_id": str(body.request_id),
            "selling_allowed": False, "activation_allowed": False}
        if not program.get("missing_baseline"):
            return {**result, "action": "certification", "run_id": None, "state": None}
        if program.get("unverified_baseline"):
            raise HTTPException(409, "Existing reference is not verified for this measurement protocol")
        cert.inactive(device, snapshot)
        run = await automatic_reference_plan(session, tid, device, body, program)
        expiry = run.expires_at.replace(tzinfo=UTC) if run.expires_at.tzinfo is None else run.expires_at
        expired = run.state == "planned" and expiry <= datetime.now(UTC)
        action = "qualification" if run.state == "planned" else "review" if run.state == "passed" and run.approved_at is None else "attention"
        if expired: action = "attention"
        return {**result, "action": action, "run_id": str(run.id), "state": run.state}


async def automatic_reference_plan(session, tid, device, body, program):
    await require_reference_shape(session, tid, device, automatic=True)
    run = await session.scalar(select(cert.HypermeshOnboardingRun).where(
        cert.HypermeshOnboardingRun.tenant_id == tid,
        cert.HypermeshOnboardingRun.device_id == device.id,
        cert.HypermeshOnboardingRun.registration_id == body.request_id,
        cert.HypermeshOnboardingRun.manifest["automatic"].as_boolean().is_(True),
        cert.HypermeshOnboardingRun.manifest["purpose"].as_string() == PURPOSE,
        cert.HypermeshOnboardingRun.manifest["measurement_protocol"].as_string().is_(None),
    ).order_by(cert.HypermeshOnboardingRun.created_at.desc()).limit(1))
    previous = run
    if run is not None:
        expiry = run.expires_at.replace(tzinfo=UTC) if run.expires_at.tzinfo is None else run.expires_at
        if (run.state == "failed" or stale_measurements(run, datetime.now(UTC))
                or run.manifest.get("hardware_shape_signature") != device.hardware_shape_signature
                or run.manifest.get("environment_hash") != device.observed_environment_hash
                or (run.state == "planned" and expiry <= datetime.now(UTC))):
            # Retire the old assignment without discarding its claim or samples.
            if run.state == "planned":
                run.state, run.completed_at = "cancelled", datetime.now(UTC)
            run = None
    if run is None:
        entry = await session.scalar(select(cert.HypermeshCatalogEntry).where(
            cert.HypermeshCatalogEntry.tenant_id == tid,
            cert.HypermeshCatalogEntry.catalog_id == program["catalog_id"]))
        if entry is None:
            raise HTTPException(409, "Configure the suite model and immutable artifact pins first")
        run_id = uuid.uuid4()
        manifest = qualification_manifest(entry, device, run_id, program["suite_id"], "automatic-first-baseline")
        manifest["automatic"] = True
        if previous is not None:
            manifest["retry_of"] = str(previous.id)
        now = datetime.now(UTC)
        run = cert.HypermeshOnboardingRun(id=run_id, tenant_id=tid, device_id=device.id,
            registration_id=body.request_id, manifest=manifest, manifest_sha256=cert.sha(manifest),
            state="planned", created_at=now, expires_at=now+timedelta(hours=24))
        session.add(run)
    return run


# Match AIuditor's first-publication window. Existing accepted reports can
# still be replayed through the owner's idempotent writer.
def measurement_expires_at(run):
    completed = run.completed_at
    if completed is None:
        return None
    if completed.tzinfo is None:
        completed = completed.replace(tzinfo=UTC)
    return completed + timedelta(days=7)


def stale_measurements(run, now):
    expiry = measurement_expires_at(run)
    return run.state == "passed" and expiry is not None and expiry < now


def review_row(run):
    report = run.evidence
    if run.manifest.get("measurement_protocol") and run.state == "passed" and report:
        report = {**report, "summary": reviewed_summary(run)}
    return {"run_id": str(run.id), "device_id": str(run.device_id), "state": run.state,
        "manifest": cert.stored_image_to_wire(run.manifest), "manifest_sha256": run.manifest_sha256,
        "evidence": report, "evidence_sha256": cert.sha(run.evidence) if run.evidence else None,
        "reviewed_by": run.approved_by, "reviewed_at": run.approved_at,
        "expires_at": run.expires_at, "measurement_expires_at": measurement_expires_at(run), "automatic": run.manifest.get("automatic", False),
        "decision": ("rejected" if run.state == "failed" else "published") if run.approved_at else "pending"}


def latest_failure_ids(tid):
    """Rank before pagination so older failures never reappear on later pages."""
    row = cert.HypermeshOnboardingRun
    ranked = select(row.id, func.row_number().over(
        partition_by=row.device_id, order_by=(row.created_at.desc(), row.id.desc())
    ).label("position")).where(
        row.tenant_id == tid, row.state == "failed",
        row.manifest["purpose"].as_string() == PURPOSE,
    ).subquery()
    return select(ranked.c.id).where(ranked.c.position == 1)


@router.get("/host-qualification/runs")
async def review_queue(request: Request, response: Response, before: uuid.UUID | None = None):
    cert.headers(response)
    tid, _ = operator(request)
    async with cert.transaction(tid) as session:
        query = select(cert.HypermeshOnboardingRun).where(
            cert.HypermeshOnboardingRun.tenant_id == tid,
            cert.HypermeshOnboardingRun.manifest["purpose"].as_string() == PURPOSE,
            or_(cert.HypermeshOnboardingRun.state != "failed",
                cert.HypermeshOnboardingRun.id.in_(latest_failure_ids(tid))))
        if before is not None:
            query = query.where(cert.HypermeshOnboardingRun.id < before)
        rows = list((await session.scalars(query.order_by(cert.HypermeshOnboardingRun.id.desc()).limit(51))).all())
        return {"runs": [review_row(row) for row in rows[:50]],
                "next_cursor": str(rows[49].id) if len(rows) > 50 else None}


async def bound_lab(session, tid, body, *, machine=False):
    run = await session.scalar(select(cert.HypermeshOnboardingRun).where(
        cert.HypermeshOnboardingRun.tenant_id == tid, cert.HypermeshOnboardingRun.id == body.run_id,
        cert.HypermeshOnboardingRun.device_id == body.device_id,
        cert.HypermeshOnboardingRun.registration_id == (None if machine else body.request_id),
    ).with_for_update())
    lab_run(run)
    if cert.sha(run.manifest) != run.manifest_sha256:
        raise HTTPException(409, "Qualification manifest changed")
    if hasattr(body, "manifest_sha256") and body.manifest_sha256 != run.manifest_sha256:
        raise HTTPException(409, "Qualification approval differs")
    return run


@router.post("/agent/onboarding/qualification/pending")
async def pending(request: Request, body: cert.OnboardingCheck, response: Response):
    """Discover or schedule the approved shape’s first reference."""
    cert.headers(response)
    tid, digest = cert.credential(request)
    async with cert.transaction(tid) as session:
        device, snapshot = await cert.authenticated_snapshot(session, tid, digest, body, lock=True)
        cert.inactive(device, snapshot)
        await cert.no_jobs_or_leases(session, tid, device.id)
        if not getattr(device, "hardware_shape_signature", None):
            return {"run": None}
        if getattr(device, "hardware_shape_signature", None):
            await resume_reference_publication(session, request, tid, device, body.request_id)
        program = await certification_program(getattr(request.app.state, "program_client", None),
            tenant_id=tid, class_id=device.class_id, nonce=body.nonce, allow_missing=True)
        if not program.get("missing_baseline") or program.get("unverified_baseline"):
            return {"run": None}
        run = await automatic_reference_plan(session, tid, device, body, program)
        if run.state != "planned":
            return {"run": None}
        if cert.sha(run.manifest) != run.manifest_sha256:
            raise HTTPException(409, "Qualification manifest changed")
        return {"run": public(run, body)}


class Claim(cert.BoundRun):
    claim_id: uuid.UUID


@router.post("/agent/onboarding/qualification/claim")
async def claim(request: Request, body: Claim, response: Response):
    cert.headers(response)
    tid, digest = cert.credential(request)
    async with cert.transaction(tid) as session:
        device, snapshot = await cert.authenticated_snapshot(session, tid, digest, body, lock=True)
        cert.inactive(device, snapshot)
        await cert.no_jobs_or_leases(session, tid, device.id)
        run = await bound_lab(session, tid, body)
        await require_reference_shape(session, tid, device, run.manifest, automatic=bool(run.manifest.get("automatic")))
        cert.unexpired(run)
        if (run.state != "planned" or run.manifest.get("measurement_protocol")
                or not run.manifest.get("automatic")):
            raise HTTPException(409, "Run is not available for agent execution")
        if run.agent_claim_id is not None:
            if run.agent_claim_id == body.claim_id:
                return public(run, body)
            raise HTTPException(409, "Run is already claimed")
        model = cert.HypermeshOnboardingRun
        existing = await session.scalar(select(model.id).where(
            model.tenant_id == tid, model.device_id == device.id,
            model.state == "planned", model.expires_at > func.now(),
            model.reserves_host(),
        ).limit(1))
        if existing is not None:
            raise HTTPException(409, "Host already has an active benchmark claim")
        run.agent_claim_id = body.claim_id
        return public(run, body)


@router.post("/agent/onboarding/qualification/plan")
async def host_plan(request: Request, body: cert.RunRequest, response: Response):
    cert.headers(response)
    tid, digest = cert.credential(request)
    async with cert.transaction(tid) as session:
        device, snapshot = await cert.authenticated_snapshot(session, tid, digest, body, lock=True)
        cert.inactive(device, snapshot)
        await cert.no_jobs_or_leases(session, tid, device.id)
        run = await bound_lab(session, tid, body)
        await require_reference_shape(session, tid, device, run.manifest, automatic=bool(run.manifest.get("automatic")))
        cert.unexpired(run)
        if run.agent_claim_id is not None:
            raise HTTPException(409, "Run is assigned to the agent")
        return public(run, body)


class Software(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kernel: str = Field(min_length=1, max_length=128)
    os_version: str = Field(min_length=1, max_length=64)
    installer_commit: str = Field(pattern=r"^[a-f0-9]{40}$")


class Sample(cert.Evidence):
    measurement_id: str = Field(pattern=r"^[a-f0-9]{64}$")


class Report(cert.BoundRun):
    claim_id: uuid.UUID | None = None
    samples: list[Sample] = Field(max_length=3)
    failure_code: Literal["", "preflight", "acquisition", "workload", "tunnel", "interrupted"] = ""
    software: Software


def summary(manifest, samples, failure):
    if failure or len(samples) != 3:
        return None
    if [e.measurement_id for e in samples] != manifest["measurement_ids"] or len(set(manifest["measurement_ids"])) != 3:
        return None
    if len({e.host_image_hash for e in samples}) != 1:
        return None
    for e in samples:
        if (e.file_hash != manifest["file_hash"] or e.image_ref != manifest["image_digest"]
                or e.context_tokens != manifest["context_tokens"]
                or e.prompt_tokens != manifest["context_tokens"]-16
                or not e.cleanup_complete or not e.tunnel_verified):
            return None
    return {"decode_tok_s": statistics.median(e.tokens_per_second for e in samples),
        "min_decode_tok_s": min(e.tokens_per_second for e in samples),
        "max_decode_tok_s": max(e.tokens_per_second for e in samples),
        "sample_ms": sum(e.sample_ms for e in samples),
        "thermal_c": max((e.thermal_c for e in samples if e.thermal_c is not None), default=None)}


def reviewed_summary(run):
    from hypermesh_service import native_certification as native

    protocol = run.manifest.get("measurement_protocol")
    if protocol in (native.PROTOCOL, native.VULKAN_PROTOCOL):
        report_type = native.VulkanReport if protocol == native.VULKAN_PROTOCOL else native.Evidence
        report = report_type.model_validate_json(json.dumps(run.evidence["native"]))
        return native.reference_summary(run, report, run.completed_at)
    return summary(run.manifest, [Sample.model_validate(cert.stored_image_to_wire(e)) for e in run.evidence["samples"]],
                   run.evidence["failure_code"])


@router.post("/agent/onboarding/qualification/result")
async def result(request: Request, body: Report, response: Response):
    cert.headers(response)
    tid, digest = cert.credential(request)
    async with cert.transaction(tid) as session:
        device, snapshot = await cert.authenticated_snapshot(session, tid, digest, body, lock=True)
        cert.inactive(device, snapshot)
        await cert.no_jobs_or_leases(session, tid, device.id)
        run = await bound_lab(session, tid, body)
        if run.agent_claim_id != body.claim_id:
            raise HTTPException(409, "Qualification claim does not match")
        payload = body.model_dump(mode="json", by_alias=True, exclude={"claim_id", "protocol_version", "nonce", "request_id", "device_id", "run_id", "manifest_sha256"})
        measured = summary(run.manifest, body.samples, body.failure_code)
        payload["summary"] = measured
        if run.evidence is not None:
            if run.evidence != payload:
                raise HTTPException(409, "Recorded qualification evidence is immutable")
        else:
            cert.unexpired(run)
            if measured is not None:
                await require_reference_shape(session, tid, device, run.manifest, automatic=bool(run.manifest.get("automatic")))
            run.evidence = payload
            run.state = "passed" if measured is not None else "failed"
            run.completed_at = datetime.now(UTC)
        receipt = public(run, body)
    if receipt["state"] == "passed":
        await publish_recorded_reference(request, body, tid, digest)
    return receipt


async def publish_recorded_reference(request, body, tenant, digest):
    # Persist completed_at and immutable measurements before the remote write.
    # A lost reply must replay the exact timestamp under the same run identity.
    async with cert.transaction(tenant) as session:
        from hypermesh_service import native_certification as native

        machine = isinstance(body, native.ResultRequest) and native.registration_key(body) is None
        if machine:
            device, current = await native.native_snapshot(session, tenant, digest, body, lock=True)
            await native.inactive_native(session, tenant, device, current, None, automatic=True)
            await cert.no_jobs_or_leases(session, tenant, device.id)
        else:
            device, _ = await cert.authenticated_snapshot(session, tenant, digest, body, lock=True)
        run = await bound_lab(session, tenant, body, machine=machine)
        if run.approved_at is not None:
            return
        await reconcile_reference(session, request, device, run)


async def reconcile_reference(session, request, device, run):
    manifest = run.manifest
    protocol = manifest.get("measurement_protocol")
    reference = None
    if run.registration_id is None:
        from hypermesh_service.native_certification import check_machine_catalog, managed_halo_recovery

        if not managed_halo_recovery(device) or run.agent_claim_id != run.id:
            raise HTTPException(409, "Managed Halo enrollment changed")
        check_machine_catalog(device, manifest["catalog_id"])
    if protocol:
        from hypermesh_service.native_certification import VULKAN_PROTOCOL, program, runtime_policy, vulkan_policy

        policy = vulkan_policy(device) if protocol == VULKAN_PROTOCOL else runtime_policy().model_dump()
        epoch = device.environment_changed_at
        if (epoch is None or epoch.isoformat() != manifest.get("inventory_epoch")
                or any(manifest.get(key) != value for key, value in policy.items()
                       if key != "collector_commit" or not (run.agent_claim_id and run.manifest.get("reboot_recovery")))):
            raise HTTPException(409, "Native inventory or runtime policy changed")
        reference = await program(request, device.tenant_id, secrets.token_hex(32),
                                  first_reference=True, class_id=device.class_id)
    measured = reviewed_summary(run)
    if measured is None:
        raise HTTPException(409, "Complete reference measurements required")
    await publish_shape_reference(
        session, getattr(request.app.state, "program_client", None), device, run, measured, reference,
    )


@router.get("/host-qualification/runs/{run_id}")
async def inspect(request: Request, run_id: uuid.UUID, response: Response):
    cert.headers(response)
    tid, _ = operator(request)
    async with cert.transaction(tid) as session:
        run = lab_run(await session.scalar(select(cert.HypermeshOnboardingRun).where(
            cert.HypermeshOnboardingRun.tenant_id == tid, cert.HypermeshOnboardingRun.id == run_id)))
        return review_row(run)


def qualification_identity(device, run):
    if run.registration_id is not None:
        return (device.path_a or {}).get("identity") == str(run.registration_id)
    from hypermesh_service.native_certification import managed_halo_recovery

    return (run.agent_claim_id == run.id and managed_halo_recovery(device)
            and device.path_a.get("intake_result") == "accepted"
            and device.path_a.get("identity") == device.serial)


def prepared_intake(device, run, reviewer, reviewed_at):
    # Preserve the exact enrollment binding when reconciling published measurements.
    if (device.id != run.device_id or device.tenant_id != run.tenant_id
            or device.class_id != run.manifest.get("class_id")
            or not device.enrolled or device.archived_at is not None
            or not qualification_identity(device, run)
            or run.manifest.get("purpose") != PURPOSE or run.state != "passed"
            or not reviewed_at or not reviewer
            or cert.sha(run.manifest) != run.manifest_sha256 or not run.evidence):
        raise HTTPException(409, "Reviewed benchmark does not match this active installation")
    measured = reviewed_summary(run)
    if measured is None:
        raise HTTPException(409, "Complete reviewed measurements are required for intake")
    state = (device.path_a or {}).get("intake_result")
    if state == "accepted":
        return device.path_a
    if state != "pending":
        raise HTTPException(409, "Hardware intake was rejected or is unknown; operator resolution required")
    return {**device.path_a, "intake_result": "accepted",
        "reviewed_by": reviewer, "reviewed_at": reviewed_at.isoformat(),
        "qualification_run_id": str(run.id), "evidence_sha256": cert.sha(run.evidence)}


def accept_reviewed_intake(device, run):
    device.path_a = prepared_intake(device, run, run.approved_by, run.approved_at)


async def require_reference_shape(session, tenant, device, manifest=None, *, automatic=False):
    from hypermesh_service.certification_shape_registry import approved_in_session

    shape = getattr(device, "hardware_shape_signature", None)
    if (not shape or not getattr(device, "observed_environment_hash", None)
            or (manifest is not None and (
                manifest.get("hardware_shape_signature") != shape
                or manifest.get("environment_hash") != device.observed_environment_hash
            ))
            or (not automatic and not await approved_in_session(session, tenant, shape))):
        raise HTTPException(409, "First reference requires the current approved hardware shape")


async def publish_shape_reference(session, program, device, run, measured, reference=None):
    """Publish a measured reference once, using the shape approval as authority."""
    tenant = device.tenant_id
    manifest = run.manifest
    await require_reference_shape(session, tenant, device, manifest, automatic=bool(run.agent_claim_id and manifest.get("measurement_protocol") or not manifest.get("measurement_protocol") and manifest.get("automatic")))
    if not isinstance(program, HttpProgramClient):
        raise HTTPException(503, "Authenticated AIuditor writer required")
    entry = await session.scalar(select(cert.HypermeshCatalogEntry).where(
        cert.HypermeshCatalogEntry.tenant_id == tenant,
        cert.HypermeshCatalogEntry.catalog_id == manifest["catalog_id"],
    ).with_for_update())
    if (entry is None or (entry.admission_id is not None and entry.origin != "upload")
            or any(getattr(entry, field) != manifest.get(key) for field, key in (
                ("quant", "quant"), ("class_id", "class_id"), ("file_hash", "file_hash"),
                ("runtime", "runtime"), ("image_ref", "image_digest"),
                ("advertised_context", "context_tokens"), ("size_bytes", "size_bytes"),
                ("onboarding_source_ref", "source_ref")))):
        raise HTTPException(409, "Reference no longer matches the catalog pins")
    if run.approved_at is not None:
        return
    reviewer = "plane:approved-hardware-shape"
    intake = prepared_intake(device, run, reviewer, run.completed_at)
    if reference is None:
        reference = await certification_program(program, tenant_id=tenant, class_id=device.class_id,
            nonce=secrets.token_hex(32), allow_missing=True, expected_runtime=manifest["runtime"])
    if (reference.get("unverified_baseline") or reference["catalog_id"] != manifest["catalog_id"]
            or reference["suite_id"] != manifest["suite_id"]):
        raise HTTPException(409, "Reference program does not match the assigned measurement")
    source = {"lab_origin": "qualification", "lab_job_id": str(run.id),
              "lab_device_id": str(device.id), "binding_sha256": run.manifest_sha256}
    if not reference.get("missing_baseline") and reference.get("baseline_source") != source:
        return
    if reference.get("missing_baseline") and stale_measurements(run, datetime.now(UTC)):
        raise HTTPException(409, "Reference measurements expired")
    accepted = await program.record_envelope(
        lab_job_id=run.id, lab_device_id=device.id, lab_origin="qualification",
        binding_sha256=run.manifest_sha256, measured_at=run.completed_at,
        tenant_id=tenant, class_id=device.class_id, catalog_id=manifest["catalog_id"],
        file_hash=manifest["file_hash"], runtime=manifest["runtime"], quant=manifest["quant"],
        context=manifest["context_tokens"], fit=True, decode_tok_s=measured["decode_tok_s"],
        thermal_c=measured["thermal_c"], if_absent=True,
    )
    if not accepted:
        raise HTTPException(503, "Reference publication failed; retry the same measurements")
    run.approved_by, run.approved_at = reviewer, datetime.now(UTC)
    if not manifest.get("measurement_protocol") and not getattr(entry, "benchmark_revision", None):
        entry.certified = True
        entry.tokens_per_sec = measured["decode_tok_s"]
    device.path_a = intake
