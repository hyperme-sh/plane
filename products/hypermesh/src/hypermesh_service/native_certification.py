"""Inventory-bound native certificates from frozen, reviewed references.

Native llama-bench depth samples are deliberately a distinct reference protocol
from the Jetson HTTP workload. Device reports are measurements, not attestation.
"""
import asyncio
from datetime import UTC, datetime, timedelta
import json
import os
import re
import math
from statistics import median
from typing import Literal
import uuid

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select

from hypermesh_service import onboarding_certification as cert
from hypermesh_service.models import HypermeshScorecard
from hypermesh_service.envelope_band import DECODE_TOLERANCE
from hypermesh_service.threshold_policy import snapshot_policy
from hypermesh_service.strix_vulkan import HALO_TEST_CLASS, VULKAN_CLASSES, VULKAN_HARDWARE_CLASSES, VULKAN_PROTOCOL, HALO_CLASSES, dispatch_pins, native_halo_alias

router = APIRouter(prefix="/hypermesh/agent/onboarding/native-certification", tags=["host-certification-onboarding"])
CLASS = "darwin-arm64-lab"
PROTOCOL = "metal-llama-bench-depth-v1"
CERTIFICATION = "native-certification-v1"
QUALIFICATION = "lab-qualification-v1"
SHA = r"^sha256:[a-f0-9]{64}$"
HEX = r"^[a-f0-9]{64}$"


def native_policy_defaults():
    return {"revision": "native-default-v1", "source": "default",
            "decode_lower_tolerance": DECODE_TOLERANCE, "decode_upper_tolerance": DECODE_TOLERANCE}


def native_profile(manifest):
    return {key: manifest.get(key) for key in (
        "class_id", "hardware_class_id", "hardware_shape_signature", "measurement_protocol",
        "catalog_id", "suite_id", "file_hash", "context_tokens", "runtime_sha256",
        "collector_commit", "os", "arch",
    )}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)


class RuntimePolicy(Strict):
    runtime_sha256: str = Field(pattern=HEX)
    collector_commit: str = Field(pattern=r"^[a-f0-9]{40}$")
    device: Literal["MTL0"] = "MTL0"


def runtime_policy():
    try:
        return RuntimePolicy.model_validate_json(os.environ.get("HYPERMESH_NATIVE_METAL_POLICY", ""))
    except ValueError:
        raise HTTPException(409, "Configure reviewed native Metal runtime and collector pins") from None


class PlanRequest(cert.RunRequest):
    first_reference: bool = False
    automatic: bool = False
    environment_hash: str = Field(pattern=SHA)
    hardware_fingerprint: str = Field(pattern=HEX)


class DepthSample(Strict):
    captured_at: AwareDatetime = Field(strict=False)
    elapsed_ms: int = Field(gt=0, le=600000)
    average_ns: float = Field(gt=0)
    prompt_tokens: Literal[0]
    depth_tokens: int = Field(ge=480, le=131040)
    generated_tokens: Literal[32]
    gpu_layers: Literal[99]


class Sample(DepthSample):
    device: Literal["MTL0"]
    backend: Literal["metal"]


class VulkanSample(DepthSample):
    device: Literal["Vulkan0"]
    backend: Literal["vulkan"]


class DepthReport(Strict):
    environment_hash: str = Field(pattern=SHA)
    hardware_fingerprint: str = Field(pattern=HEX)
    file_hash: str = Field(pattern=SHA)
    runtime_sha256: str = Field(pattern=HEX)
    collector_commit: str = Field(pattern=r"^[a-f0-9]{40}$")
    started_at: AwareDatetime = Field(strict=False)
    completed_at: AwareDatetime = Field(strict=False)
    cleanup_complete: Literal[True]
    physical_acceptance: Literal[False]


class Evidence(DepthReport):
    os: Literal["darwin"]
    arch: Literal["arm64"]
    samples: list[Sample] = Field(min_length=3, max_length=3)


class VulkanReport(DepthReport):
    os: Literal["linux"]
    arch: Literal["amd64"]
    samples: list[VulkanSample] = Field(min_length=3, max_length=3)


class ResultRequest(cert.BoundRun):
    evidence: Evidence | VulkanReport


async def program(request, tid, nonce, *, first_reference=False, class_id=CLASS):
    return await cert.certification_program(request.app.state.program_client,
        tenant_id=tid, class_id=class_id, nonce=nonce,
        expected_runtime=VULKAN_PROTOCOL if class_id in VULKAN_CLASSES else PROTOCOL, allow_missing=first_reference)


def frozen(entry, reference, policy, body, inventory_epoch, *, first_reference=False, host_name=None):
    if first_reference:
        if (not reference.get("missing_baseline") or reference.get("unverified_baseline")
                or entry is None or not isinstance(entry.advertised_context, int)
                or not 512 <= entry.advertised_context <= 131072
                or not isinstance(entry.file_hash, str) or not re.fullmatch(SHA, entry.file_hash)
                or entry.image_ref is not None):
            raise HTTPException(409, "A first native reference requires an empty suite baseline and matching catalog pins")
        reference = {"suite_id": reference["suite_id"], "catalog_id": reference["catalog_id"],
                     "file_hash": entry.file_hash, "context_tokens": entry.advertised_context,
                     "decode_tok_s": 0, "thermal_c": None}
    if (entry is None or entry.class_id != CLASS or entry.format != "gguf"
            or entry.runtime != PROTOCOL or entry.file_hash != reference["file_hash"]
            or entry.advertised_context != reference["context_tokens"]
            or not cert.source_ok(entry.onboarding_source_ref)
            or not isinstance(entry.size_bytes, int) or not 0 < entry.size_bytes <= 512 * 2**30
            or reference["thermal_c"] is not None):
        raise HTTPException(409, "Configure matching reviewed native model pins and a Metal depth reference without thermal policy")
    manifest = {**reference, **policy.model_dump(), "class_id": CLASS,
        "purpose": CERTIFICATION, "measurement_protocol": PROTOCOL,
        "source_ref": entry.onboarding_source_ref, "size_bytes": entry.size_bytes,
        "environment_hash": body.environment_hash, "hardware_fingerprint": body.hardware_fingerprint,
        "inventory_epoch": inventory_epoch.isoformat(),
        "os": "darwin", "arch": "arm64", "samples": 3, "generated_tokens": 32,
        "physical_acceptance": False}
    if first_reference:
        manifest.update(purpose=QUALIFICATION, automatic=True, host_name=host_name,
                        quant=entry.quant, image_digest=None, runtime=PROTOCOL)
    return manifest


async def entry_for(session, tid, catalog):
    return await session.scalar(select(cert.HypermeshCatalogEntry).where(
        cert.HypermeshCatalogEntry.tenant_id == tid, cert.HypermeshCatalogEntry.catalog_id == catalog))


def vulkan_policy(device):
    alias = native_halo_alias(device)
    try:
        raw = json.loads(os.environ.get("HYPERMESH_NATIVE_VULKAN_POLICY", ""))
        policy = raw[HALO_CLASSES[alias]]
        if not isinstance(policy, dict):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise HTTPException(409, "Configure reviewed runtime and collector pins for this Halo") from None
    return policy


def registration_key(body):
    return None if body.request_id == body.device_id else body.request_id


def managed_halo_recovery(device):
    from hypermesh_service.managed_lab_fixture import matches

    return (device.class_id in VULKAN_HARDWARE_CLASSES
            and getattr(device, "reboot_required", False) and device.lab and matches(device))


def managed_halo_renewal(device):
    """An already qualified TEST machine can renew against its existing reference."""
    from hypermesh_service.managed_lab_fixture import matches

    return (os.environ.get("HYPERMESH_DEPLOYMENT_TIER") == "test"
            and device.class_id in VULKAN_HARDWARE_CLASSES
            and getattr(device, "reboot_required", None) is False and device.lab and matches(device)
            and device.sell_state == "selling" and device.path_b_state == "green"
            and device.last_path_b_at is not None)


def check_machine_catalog(device, catalog):
    if catalog != "native-llama-3.1-8b-q4-" + device.class_id:
        raise HTTPException(409, "Managed Halo suite does not match its class catalog")


async def native_snapshot(session, tid, digest, body, *, lock=False):
    """Use the existing machine signing context for token-enrolled TEST slots only."""
    if registration_key(body) is not None:
        return await cert.authenticated_snapshot(session, tid, digest, body, lock=lock)
    from hypermesh_service.machine_identity import access_allowed, legacy_snapshot
    from hypermesh_service.models import HypermeshHardwareClass

    if not digest.startswith("msi:") or not await access_allowed(tid, body.device_id, body.device_id, digest[4:]):
        raise HTTPException(401, "Current managed machine credential required")
    query = select(cert.HypermeshDevice).where(
        cert.HypermeshDevice.tenant_id == tid, cert.HypermeshDevice.id == body.device_id)
    if lock:
        query = query.with_for_update()
    device = await session.scalar(query.execution_options(populate_existing=True))
    if device is None or not (managed_halo_recovery(device) or managed_halo_renewal(device)):
        raise HTTPException(403, "Declared TEST Halo recovery or renewal required")
    await legacy_snapshot(session, tid, device, None)
    if isinstance(body, PlanRequest) and not device.reboot_required:
        if body.first_reference or device.certified_environment_hash == device.observed_environment_hash:
            raise HTTPException(409, "Renewal requires changed inventory and an existing reference")
    if isinstance(body, PlanRequest) and (
            not body.automatic or body.environment_hash != device.observed_environment_hash):
        raise HTTPException(409, "Automatic current-environment certification required")
    available = await session.scalar(select(HypermeshHardwareClass.id).where(
        HypermeshHardwareClass.tenant_id == tid, HypermeshHardwareClass.class_id == device.class_id))
    return device, {"class_available": available is not None, "path_a_state": device.path_a.get("intake_result")}


def uses_published_test_collector(device, *, automatic, first_reference):
    if automatic and not first_reference and managed_halo_renewal(device):
        return True
    return (
        os.environ.get("HYPERMESH_DEPLOYMENT_TIER") == "test"
        and (device.class_id == HALO_TEST_CLASS or managed_halo_recovery(device))
        and getattr(device, "reboot_required", False)
        and automatic
        and (not first_reference or automatic)
    )


async def published_test_collector(request, device):
    from hypermesh_service.updates.source import ReleaseNotFound, UpdateSourceUnavailable

    runtime = getattr(request.app.state, "agent_updates", None)
    if runtime is None:
        raise HTTPException(503, "TEST Host release channel unavailable")
    try:
        async with asyncio.timeout(10):
            release = await runtime.source.public_index("test")
    except (ReleaseNotFound, UpdateSourceUnavailable, TimeoutError):
        raise HTTPException(503, "TEST Host release channel unavailable") from None
    health = request.app.state.hm_store.device_health_for(device.tenant_id).get(device.id)
    if (health is None or not timedelta(0) <= datetime.now(UTC) - health.received_at <= timedelta(minutes=2)
            or health.build_channel != "test" or health.build_number != release["build"]
            or health.build_commit != release["commit"]):
        raise HTTPException(409, "Wait for the current published TEST Host build to report")
    return release["commit"]


def vulkan_manifest(device, entry, reference, body, *, first_reference=False, collector=None, automatic=False):
    if first_reference:
        if ((device.class_id != HALO_TEST_CLASS and not (
                automatic and collector and managed_halo_recovery(device)))
                or os.environ.get("HYPERMESH_DEPLOYMENT_TIER") != "test"
                or not reference.get("missing_baseline") or reference.get("unverified_baseline") or entry is None):
            raise HTTPException(409, "A first Halo reference requires an empty TEST suite baseline")
        reference = {**reference, "file_hash": entry.file_hash, "context_tokens": entry.advertised_context,
                     "decode_tok_s": 0, "thermal_c": None}
    policy = vulkan_policy(device)
    if collector is not None:
        policy = {**policy, "collector_commit": collector}
    pins = dispatch_pins(device, entry, reference, policy, reboot_recovery=collector is not None, bronze_benchmark=automatic)
    if reference["thermal_c"] is not None:
        raise HTTPException(409, "Vulkan certification requires a reference without thermal policy")
    manifest = {**pins, "purpose": CERTIFICATION, "hardware_fingerprint": body.hardware_fingerprint,
                "decode_tok_s": reference["decode_tok_s"]}
    if first_reference:
        manifest.update(purpose=QUALIFICATION, automatic=True, host_name=device.host_name,
                        quant=entry.quant, image_digest=None, runtime=VULKAN_PROTOCOL)
        if collector is not None:
            manifest["reboot_recovery"] = True
    return manifest


async def vulkan_capacity(request, tid, device, run, *, reserve):
    from hypermesh_service.scoped_enrollment import SHARED_SERIAL_PREFIX

    authority = request.app.state.hm_store.shared_capacity
    if authority is not None and (tid, device.id) in authority.devices:
        await authority.certification_reservation(tid, device.id, run, reserve=reserve)
    elif device.class_id == HALO_TEST_CLASS or device.serial.startswith(SHARED_SERIAL_PREFIX):
        raise HTTPException(503, "Shared host capacity authority is not configured for this device")


def native_device(device):
    if device.class_id in VULKAN_CLASSES:
        native_halo_alias(device)
        return
    from hypermesh_service.experimental_classes import require_experimental_admission
    require_experimental_admission(CLASS)
    if device.class_id != CLASS:
        raise HTTPException(409, "Native certification requires the enrolled Darwin class")


async def inactive_native(session, tid, device, current, registration_id, *, automatic):
    recovery = registration_id is None and automatic and managed_halo_recovery(device)
    renewal = registration_id is None and automatic and managed_halo_renewal(device)
    if (recovery or renewal) and (current["path_a_state"] != "accepted" or device.admin_selling_hold
                     or device.leaser_selling_hold or device.sell_state not in ("draining", "selling", "n/a")):
        raise HTTPException(409, "Managed recovery requires accepted intake and no owner hold")
    cert.inactive(device, current, retry=True, reboot_recovery=True, managed_recovery=recovery, managed_renewal=renewal)
    if device.path_b_state == "suspended":
        own_failure = await session.scalar(select(cert.HypermeshOnboardingRun).where(
            cert.HypermeshOnboardingRun.tenant_id == tid,
            cert.HypermeshOnboardingRun.device_id == device.id,
            cert.HypermeshOnboardingRun.registration_id == registration_id,
            cert.HypermeshOnboardingRun.state == "failed",
            cert.HypermeshOnboardingRun.completed_at == device.last_path_b_at,
            cert.HypermeshOnboardingRun.manifest["purpose"].as_string() == "native-certification-v1",
        ).limit(1))
        if own_failure is None:
            raise HTTPException(409, "Review unrelated suspension before native certification retry")


async def bind_native_shape(session, tenant, device, manifest, *, first_reference, automatic=False):
    signature = getattr(device, "hardware_shape_signature", None)
    if signature is None:
        return
    if not first_reference and not automatic:
        from hypermesh_service.certification_shape_registry import approved_in_session

        if not await approved_in_session(session, tenant, signature):
            raise HTTPException(409, "This hardware shape is awaiting approval")
    manifest["hardware_shape_signature"] = signature


@router.post("/plan")
async def plan(request: Request, body: PlanRequest, response: Response):
    cert.headers(response)
    tid, digest = cert.credential(request)
    receipt = await plan_native(request, body, tid, digest)
    if receipt["manifest"]["measurement_protocol"] == VULKAN_PROTOCOL and receipt["state"] == "planned":
        # Persist the run before reserving. A retried plan can acquire the same
        # reservation after a lost response, and cleanup always has an owner row.
        async with cert.transaction(tid) as session:
            device, current = await native_snapshot(session, tid, digest, body, lock=True)
            native_device(device)
            if device.class_id != receipt["manifest"]["class_id"]:
                raise HTTPException(409, "Vulkan host class changed before capacity reservation")
            await inactive_native(session, tid, device, current, registration_key(body), automatic=body.automatic)
            await cert.no_jobs_or_leases(session, tid, device.id)
            run = await session.scalar(select(cert.HypermeshOnboardingRun).where(
                cert.HypermeshOnboardingRun.tenant_id == tid, cert.HypermeshOnboardingRun.device_id == device.id,
                cert.HypermeshOnboardingRun.id == body.run_id,
                cert.HypermeshOnboardingRun.registration_id == registration_key(body),
            ).with_for_update())
            if (run is None or run.state != "planned" or run.manifest_sha256 != receipt["manifest_sha256"]
                    or device.observed_environment_hash != run.manifest["environment_hash"]
                    or getattr(device, "hardware_shape_signature", None) != run.manifest.get("hardware_shape_signature")
                    or device.environment_changed_at is None
                    or device.environment_changed_at.isoformat() != run.manifest["inventory_epoch"]):
                raise HTTPException(409, "Vulkan assignment changed before capacity reservation")
            cert.unexpired(run)
            await vulkan_capacity(request, tid, device, run.id, reserve=True)
    return receipt


async def plan_native(request, body, tid, digest):
    async with cert.transaction(tid) as session:
        device, current = await native_snapshot(session, tid, digest, body)
        native_device(device)
        await inactive_native(session, tid, device, current, registration_key(body), automatic=body.automatic)
        class_id = device.class_id
        if body.automatic:
            from hypermesh_service.shared_capacity import native_maintenance_clear

            if not await native_maintenance_clear(request.app.state.hm_store, device):
                raise HTTPException(409, "Wait for shared TEST maintenance release")
        release_collector = None
        moving_collector = uses_published_test_collector(
            device, automatic=body.automatic, first_reference=body.first_reference)
        if moving_collector:
            replay = await session.scalar(select(cert.HypermeshOnboardingRun.id).where(
                cert.HypermeshOnboardingRun.tenant_id == tid,
                cert.HypermeshOnboardingRun.id == body.run_id))
    if moving_collector and replay is None:
        release_collector = await published_test_collector(request, device)
    vulkan = class_id in VULKAN_CLASSES
    recover_reference = body.automatic and not body.first_reference and (
        (registration_key(body) is None and device.reboot_required) or class_id == CLASS or (class_id == HALO_TEST_CLASS and os.environ.get("HYPERMESH_DEPLOYMENT_TIER") == "test")
    )
    reference = await program(
        request, tid, body.nonce, first_reference=body.first_reference or recover_reference, class_id=class_id,
    )
    if registration_key(body) is None:
        check_machine_catalog(device, reference["catalog_id"])
    if recover_reference and reference.get("missing_baseline") and not reference.get("unverified_baseline"):
        from hypermesh_service.lab_qualification import resume_reference_publication

        # The collector may have disconnected after Plane committed its
        # measurements. Reconcile them before requiring a published reference.
        async with cert.transaction(tid) as session:
            device, current = await native_snapshot(session, tid, digest, body, lock=True)
            native_device(device)
            await inactive_native(session, tid, device, current, registration_key(body), automatic=body.automatic)
            await cert.no_jobs_or_leases(session, tid, device.id)
            if (device.class_id == class_id and getattr(device, "hardware_shape_signature", None)
                    and device.observed_environment_hash == body.environment_hash):
                await resume_reference_publication(
                    session, request, tid, device, registration_key(body), protocol=VULKAN_PROTOCOL if vulkan else PROTOCOL,
                )
    if recover_reference and reference.get("missing_baseline"):
        reference = await program(request, tid, body.nonce, first_reference=True, class_id=class_id)
        if reference.get("missing_baseline") and not reference.get("unverified_baseline"):
            raise HTTPException(409, "Native benchmark reference required")
        if reference.get("unverified_baseline"):
            raise HTTPException(409, "Existing native benchmark reference is unverified")
    policy = None if vulkan else runtime_policy()
    async with cert.transaction(tid) as session:
        device, current = await native_snapshot(session, tid, digest, body, lock=True)
        native_device(device)
        await inactive_native(session, tid, device, current, registration_key(body), automatic=body.automatic)
        await cert.no_jobs_or_leases(session, tid, device.id)
        now = datetime.now(UTC)
        if device.observed_environment_hash != body.environment_hash or device.environment_changed_at is None:
            device.environment_changed_at = now
            device.certified_environment_hash = None
        device.observed_environment_hash = body.environment_hash
        if device.class_id != class_id:
            raise HTTPException(409, "Host class changed during native planning")
        existing = await session.scalar(select(cert.HypermeshOnboardingRun).where(
            cert.HypermeshOnboardingRun.tenant_id == tid, cert.HypermeshOnboardingRun.id == body.run_id).with_for_update())
        collector = None
        if uses_published_test_collector(device, automatic=body.automatic, first_reference=body.first_reference):
            collector = existing.manifest.get("collector_commit") if existing is not None else release_collector
            if not collector:
                raise HTTPException(409, "TEST collector assignment changed; retry planning")
        if registration_key(body) is None:
            check_machine_catalog(device, reference["catalog_id"])
        entry = await entry_for(session, tid, reference["catalog_id"])
        manifest = (vulkan_manifest(device, entry, reference, body,
                                    first_reference=body.first_reference, collector=collector, automatic=body.automatic) if vulkan else
                    frozen(entry, reference, policy, body, device.environment_changed_at,
                           first_reference=body.first_reference, host_name=device.host_name))
        if body.automatic and not getattr(device, "hardware_shape_signature", None):
            raise HTTPException(409, "Automatic native certification requires hardware inventory")
        await bind_native_shape(session, tid, device, manifest,
                                first_reference=body.first_reference, automatic=body.automatic)
        if body.first_reference:
            from hypermesh_service.lab_qualification import require_reference_shape
            await require_reference_shape(session, tid, device, manifest, automatic=body.automatic)
        if existing is not None:
            if "certification_policy" in existing.manifest:
                manifest["certification_policy"] = existing.manifest["certification_policy"]
            if (existing.device_id != device.id or existing.registration_id != registration_key(body)
                    or existing.manifest != manifest
                    or bool(existing.agent_claim_id) != body.automatic):
                raise HTTPException(409, "Native run belongs to another installation or workload")
            cert.unexpired(existing)
            return cert.public_run(existing, body)
        now = datetime.now(UTC)
        if body.first_reference:
            from hypermesh_service.lab_qualification import stale_measurements

            latest = await session.scalar(select(cert.HypermeshOnboardingRun).where(
                cert.HypermeshOnboardingRun.tenant_id == tid,
                cert.HypermeshOnboardingRun.device_id == device.id,
                cert.HypermeshOnboardingRun.registration_id == registration_key(body),
                cert.HypermeshOnboardingRun.manifest_sha256 == cert.sha(manifest),
                cert.HypermeshOnboardingRun.state == "passed",
                cert.HypermeshOnboardingRun.approved_at.is_(None),
            ).order_by(cert.HypermeshOnboardingRun.completed_at.desc()).limit(1))
            if latest is not None and not stale_measurements(latest, now):
                raise HTTPException(409, "Review the completed native reference run first")
        busy = await session.scalar(select(cert.HypermeshOnboardingRun).where(
            cert.HypermeshOnboardingRun.tenant_id == tid, cert.HypermeshOnboardingRun.device_id == device.id,
            cert.HypermeshOnboardingRun.state == "planned", cert.HypermeshOnboardingRun.expires_at > now).limit(1))
        if busy:
            busy_workload = {key: value for key, value in busy.manifest.items() if key != "certification_policy"}
            if vulkan or busy.manifest.get("measurement_protocol") == VULKAN_PROTOCOL:
                raise HTTPException(409, "Complete or expire the existing native run first")
            if (busy.manifest.get("purpose") != manifest["purpose"]
                    or busy.manifest.get("measurement_protocol") != PROTOCOL or busy_workload == manifest):
                raise HTTPException(409, "Complete or expire the existing onboarding run first")
            # Only this authenticated installation's native run can be
            # superseded, and only when its frozen pins/inventory differ.
            if busy.registration_id != registration_key(body):
                raise HTTPException(409, "Existing onboarding run belongs to another installation")
            busy.state, busy.completed_at = "cancelled", now
            busy.evidence = {"cancelled_reason": "Native inventory or reviewed workload changed",
                             "superseded_by": str(body.run_id)}
        if not body.first_reference and manifest.get("hardware_shape_signature"):
            manifest["certification_policy"] = await snapshot_policy(
                session, tid, native_profile(manifest), native_policy_defaults(),
            )
        run = cert.HypermeshOnboardingRun(id=body.run_id, tenant_id=tid, device_id=device.id,
            registration_id=registration_key(body), manifest=manifest, manifest_sha256=cert.sha(manifest),
            agent_claim_id=body.run_id if body.automatic else None,
            state="planned", created_at=now, expires_at=now + timedelta(hours=1))
        session.add(run)
        return cert.public_run(run, body)


def native_rates(run, evidence, now):
    m = run.manifest
    protocol = m.get("measurement_protocol")
    if protocol == PROTOCOL and m.get("class_id") == CLASS and isinstance(evidence, Evidence):
        device = "MTL0"
    elif (protocol == VULKAN_PROTOCOL and m.get("class_id") in VULKAN_CLASSES
          and isinstance(evidence, VulkanReport)):
        physical_class = m.get("hardware_class_id", m["class_id"])
        if (physical_class not in VULKAN_HARDWARE_CLASSES
                or (m["class_id"] != HALO_TEST_CLASS and physical_class != m["class_id"])):
            raise HTTPException(409, "Vulkan manifest does not bind the physical GPU class")
        device = "Vulkan0"
    else:
        raise HTTPException(409, "Native measurement protocol does not match the host class")
    if (m.get("purpose") not in (CERTIFICATION, QUALIFICATION) or m.get("device") != device
            or any(getattr(evidence, key) != m[key] for key in (
                "environment_hash", "hardware_fingerprint", "file_hash", "runtime_sha256", "collector_commit", "os", "arch"))):
        raise HTTPException(409, "Native evidence differs from the frozen installation or workload")
    start = run.created_at.replace(tzinfo=UTC) if run.created_at.tzinfo is None else run.created_at
    if not start <= evidence.started_at < evidence.completed_at <= now + timedelta(seconds=5):
        raise HTTPException(409, "Fresh measurements after native planning are required")
    previous = evidence.started_at
    rates = []
    for sample in evidence.samples:
        end = sample.captured_at + timedelta(milliseconds=sample.elapsed_ms)
        if (not previous <= sample.captured_at < end <= evidence.completed_at
                or sample.average_ns > sample.elapsed_ms * 1e6
                or sample.depth_tokens + sample.generated_tokens != m["context_tokens"]
                or sample.device != m["device"]):
            raise HTTPException(409, "Incomplete, overlapping or inconsistent native context sample")
        previous = end
        rate = 32 * 1e9 / sample.average_ns
        if not math.isfinite(rate) or rate <= 0:
            raise HTTPException(409, "Native decode rate is invalid")
        rates.append(rate)
    return rates


def reference_summary(run, report, completed):
    if completed.tzinfo is None:
        completed = completed.replace(tzinfo=UTC)
    rates = native_rates(run, report, completed)
    return {"decode_tok_s": median(rates), "min_decode_tok_s": min(rates),
            "max_decode_tok_s": max(rates), "thermal_c": None,
            "sample_ms": sum(sample.elapsed_ms for sample in report.samples)}


def evaluate_rates(m, rates):
    policy = m.get("certification_policy") or native_policy_defaults()
    passed = all(cert.within_class_band(decode_tok_s=rate, thermal_c=None,
        tolerance=policy["decode_lower_tolerance"], upper_tolerance=policy["decode_upper_tolerance"],
        envelope=cert.SimpleNamespace(decode_tok_s=m["decode_tok_s"], thermal_c=None)).ok for rate in rates)
    return passed, median(rates)


@router.post("/result")
async def result(request: Request, body: ResultRequest, response: Response):
    cert.headers(response)
    tid, digest = cert.credential(request)
    receipt = await record_result(request, body, tid, digest)
    if receipt["manifest"]["purpose"] == QUALIFICATION and receipt["state"] == "passed":
        from hypermesh_service.lab_qualification import publish_recorded_reference
        await publish_recorded_reference(request, body, tid, digest)
    return receipt


async def record_result(request, body, tid, digest):
    # A completed authenticated receipt survives upstream outages and policy
    # withdrawal; returning it never stamps or refreshes a certificate.
    async with cert.transaction(tid) as session:
        device, _ = await native_snapshot(session, tid, digest, body)
        native_device(device)
        saved = await session.scalar(select(cert.HypermeshOnboardingRun).where(
            cert.HypermeshOnboardingRun.tenant_id == tid, cert.HypermeshOnboardingRun.id == body.run_id,
            cert.HypermeshOnboardingRun.device_id == device.id,
            cert.HypermeshOnboardingRun.registration_id == registration_key(body)))
        if (saved is None or saved.manifest.get("purpose") not in (CERTIFICATION, QUALIFICATION)
                or saved.manifest.get("measurement_protocol") != (VULKAN_PROTOCOL if isinstance(body.evidence, VulkanReport) else PROTOCOL)
                or saved.manifest_sha256 != body.manifest_sha256 or cert.sha(saved.manifest) != body.manifest_sha256):
            raise HTTPException(409, "Native run or manifest binding differs")
        class_id = device.class_id
        protocol = saved.manifest["measurement_protocol"]
        vulkan = protocol == VULKAN_PROTOCOL
        if vulkan != (class_id in VULKAN_CLASSES) or saved.manifest["class_id"] != class_id:
            raise HTTPException(409, "Native result class differs from its assignment")
        first_reference = saved.manifest["purpose"] == QUALIFICATION
        if first_reference and registration_key(body) is None and not managed_halo_recovery(device):
            raise HTTPException(409, "Renewal cannot establish a first reference")
        evidence = body.evidence.model_dump(mode="json")
        if first_reference:
            evidence = {"native": evidence}
        if saved.state != "planned":
            if saved.evidence != evidence:
                raise HTTPException(409, "Completed native evidence is immutable")
            return cert.public_run(saved, body)
    reference = await program(request, tid, body.nonce, first_reference=first_reference, class_id=class_id)
    policy = None if vulkan else runtime_policy()
    async with cert.transaction(tid) as session:
        device, current = await native_snapshot(session, tid, digest, body, lock=True)
        native_device(device)
        run = await session.scalar(select(cert.HypermeshOnboardingRun).where(
            cert.HypermeshOnboardingRun.tenant_id == tid, cert.HypermeshOnboardingRun.id == body.run_id,
            cert.HypermeshOnboardingRun.device_id == device.id,
            cert.HypermeshOnboardingRun.registration_id == registration_key(body)).with_for_update())
        if run is None or run.manifest_sha256 != body.manifest_sha256 or cert.sha(run.manifest) != body.manifest_sha256:
            raise HTTPException(409, "Native run or manifest binding differs")
        if run.state != "planned":
            if run.evidence != evidence:
                raise HTTPException(409, "Completed native evidence is immutable")
            return cert.public_run(run, body)
        await inactive_native(session, tid, device, current, registration_key(body), automatic=bool(run.agent_claim_id))
        await cert.no_jobs_or_leases(session, tid, device.id)
        cert.unexpired(run)
        if (device.class_id != class_id or device.environment_changed_at is None
                or device.observed_environment_hash != run.manifest["environment_hash"]):
            raise HTTPException(409, "Inventory or class changed; plan a fresh native run")
        if registration_key(body) is None:
            check_machine_catalog(device, reference["catalog_id"])
        entry = await entry_for(session, tid, reference["catalog_id"])
        manifest_reference = reference
        if first_reference and run.manifest.get("hardware_shape_signature") and not reference.get("unverified_baseline"):
            from hypermesh_service.certification_shape_registry import approved_in_session

            if run.agent_claim_id or await approved_in_session(session, tid, run.manifest["hardware_shape_signature"]):
                # Rebuild the original assignment after a create-only write whose
                # response was lost, or after another host published first.
                manifest_reference = {**reference, "missing_baseline": True}
        collector = None
        if uses_published_test_collector(device, automatic=bool(run.agent_claim_id), first_reference=first_reference):
            collector = run.manifest["collector_commit"]
        expected = (vulkan_manifest(device, entry, manifest_reference, body.evidence,
                                    first_reference=first_reference, collector=collector, automatic=bool(run.agent_claim_id)) if vulkan else
                    frozen(entry, manifest_reference, policy, body.evidence, device.environment_changed_at,
                           first_reference=first_reference, host_name=device.host_name))
        await bind_native_shape(session, tid, device, expected, first_reference=first_reference, automatic=bool(run.agent_claim_id))
        if "certification_policy" in run.manifest:
            expected["certification_policy"] = run.manifest["certification_policy"]
        if expected != run.manifest:
            raise HTTPException(409, "Inventory, reference or runtime policy changed; plan a fresh native run")
        if vulkan:
            await vulkan_capacity(request, tid, device, run.id, reserve=False)
        now = datetime.now(UTC)
        if first_reference:
            native_rates(run, body.evidence, now)
            run.evidence, run.completed_at, run.state = evidence, now, "passed"
            return cert.public_run(run, body)
        samples = native_rates(run, body.evidence, now)
        passed, rate = evaluate_rates(run.manifest, samples)
        native_summary = {
            "profile": native_profile(run.manifest),
            "reference_rate": run.manifest["decode_tok_s"],
            "sample_count": len(samples),
            "min_tok_s": min(samples), "median_tok_s": rate, "max_tok_s": max(samples),
        }
        run.evidence, run.completed_at = evidence, now
        run.state = "passed" if passed else "failed"
        measured_image = "sha256:" + body.evidence.runtime_sha256
        if passed:
            device.path_b_state = "green"
            device.last_path_b_at = now
            device.certified_environment_hash = body.evidence.environment_hash
            device.last_image_hash = measured_image
        elif device.path_b_state == "suspended":
            device.path_b_state = "uncertified"
        job = cert.HypermeshJob(id=run.id, tenant_id=tid, device_id=device.id,
            kind="compact_cert", status=run.state, created_at=run.created_at, completed_at=now,
            result_effects_completed_at=now, environment_hash=body.evidence.environment_hash,
            catalog_id=reference["catalog_id"], suite_id=reference["suite_id"], runtime=protocol,
            file_hash=reference["file_hash"], image_hash=measured_image,
            certification_policy=run.manifest.get("certification_policy"),
            certification_evidence={"native_calibration": native_summary},
            dispatch_skip_reason=None if passed else "Native sample outside reviewed class band")
        session.add(job)
        if not passed:
            return cert.public_run(run, body)
        score = await session.scalar(select(HypermeshScorecard).where(
            HypermeshScorecard.tenant_id == tid, HypermeshScorecard.device_id == device.id,
            HypermeshScorecard.catalog_id == reference["catalog_id"]).with_for_update())
        if score is None:
            score = HypermeshScorecard(id=uuid.uuid4(), tenant_id=tid, device_id=device.id,
                catalog_id=reference["catalog_id"], class_id=class_id)
            session.add(score)
        score.certification_job_id, score.environment_hash = run.id, body.evidence.environment_hash
        score.serial, score.image_hash = device.serial, device.last_image_hash
        score.runtime, score.prompt_pack = protocol, reference["suite_id"]
        score.host_version = body.evidence.collector_commit
        score.thermal_c = None
        score.image_ref = None
        score.source_repo = score.source_commit = score.source_path = score.content_sha256 = None
        score.recorded_at, score.decode_tok_s = now, rate
        score.sample_ms = sum(s.elapsed_ms for s in body.evidence.samples)
        score.sustained = False
        return cert.public_run(run, body)
