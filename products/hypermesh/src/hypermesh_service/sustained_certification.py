"""Versioned full-context qualification and sustained decode renewal."""
from datetime import UTC, datetime, timedelta
import hashlib
import logging
import math
import re
from types import SimpleNamespace
from typing import Literal
import uuid

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from hypermesh_service.domain.models import CertJob, JobKind, JobStatus, PlaneRole, offers_model_lease
from hypermesh_service.lab_reports import SUSTAINED_PROTOCOLS, sustained_binding, canonical
from hypermesh_service.recertification import certification_current, certification_slot, occupied_for_certification

from hypermesh_service.runtime_images import runtime_image, runtime_image_ok, stored_image_to_wire

from hypermesh_service.domain.models import placement_blocked

PROTOCOL = "sustained-decode-v2"
SERIES_PROTOCOL = "sustained-decode-v3"
router = APIRouter(prefix="/hypermesh", tags=["sustained-certification"])
log = logging.getLogger(__name__)


class Measurement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image_ref: str = Field(max_length=256, serialization_alias="image_digest")
    _image_tag = field_validator("image_ref")(runtime_image)
    decode_tokens: StrictInt = Field(ge=64, le=4096)
    decode_elapsed_ms: StrictInt = Field(ge=1, le=120000)
    context_prompt_tokens: StrictInt = Field(ge=1, le=131072)
    context_generated_tokens: StrictInt = Field(ge=1, le=4096)
    context_elapsed_ms: StrictInt = Field(ge=1, le=180000)

    @property
    def rate(self):
        return self.decode_tokens * 1000 / self.decode_elapsed_ms


class DecodeRepetition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decode_tokens: StrictInt = Field(ge=64, le=64)
    decode_elapsed_ms: StrictInt = Field(ge=1, le=120000)


class SeriesMeasurement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image_ref: str = Field(max_length=256, serialization_alias="image_digest")
    _image_tag = field_validator("image_ref")(runtime_image)
    context_prompt_tokens: StrictInt = Field(ge=1, le=131072)
    context_generated_tokens: StrictInt = Field(ge=16, le=16)
    context_elapsed_ms: StrictInt = Field(ge=1, le=180000)
    warmup: DecodeRepetition
    samples: list[DecodeRepetition] = Field(min_length=3, max_length=3)

    def summary(self):
        from controlplane_events.contracts import sustained_series_summary

        return sustained_series_summary([sample.model_dump() for sample in self.samples])

    @property
    def rate(self):
        return self.summary()["median_tok_s"]

    @property
    def decode_elapsed_ms(self):
        return sum(sample.decode_elapsed_ms for sample in self.samples)


class Result(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device_id: uuid.UUID
    job_id: uuid.UUID
    environment_hash: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    measurement_protocol: Literal["sustained-decode-v2", "sustained-decode-v3"]
    passed: bool
    file_hash: str | None = None
    measurement: Measurement | SeriesMeasurement | None = None
    thermal_c: float | None = Field(default=None, allow_inf_nan=False, ge=-40, le=150)
    runtime_image_id: str | None = Field(default=None, pattern=r"^sha256:[a-f0-9]{64}$")
    runtime_manifest_digest: str | None = Field(default=None, pattern=r"^sha256:[a-f0-9]{64}$")
    jetson_l4t_release: str | None = Field(default=None, pattern=r"^R[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$")

    @model_validator(mode="after")
    def complete(self):
        expected = SeriesMeasurement if self.measurement_protocol == SERIES_PROTOCOL else Measurement
        if self.measurement is not None and not isinstance(self.measurement, expected):
            raise ValueError("The measurement must match its assigned protocol")
        if self.passed and (self.measurement is None or re.fullmatch(r"sha256:[a-f0-9]{64}", self.file_hash or "") is None):
            raise ValueError("Successful qualification requires measured model bytes and timing")
        if self.runtime_image_id is not None and self.measurement is None:
            raise ValueError("Runtime image identity requires a measurement")
        if (self.runtime_manifest_digest is not None or self.jetson_l4t_release is not None) and self.runtime_image_id is None:
            raise ValueError("Manifest digest and Jetson release require a measured runtime image")
        return self


class SoakRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    class_id: str = Field(min_length=1, max_length=64)
    catalog_id: str = Field(min_length=1, max_length=64)
    measurement_protocol: Literal["sustained-decode-v2"]


def capable(store, device, now=None):
    health = store.device_health_for(device.tenant_id).get(device.id)
    return capable_health(device, health, now)


def capable_health(device, health, now=None):
    now = now or datetime.now(UTC)
    return bool(device.class_id in {"nx-volume", "agx-large"} and health and PROTOCOL in (health.certification_protocols or [])
        and timedelta(0) <= now-health.received_at < timedelta(minutes=3))


def binding(store, device, catalog, protocol=PROTOCOL):
    entry = store.catalog_for(device.tenant_id).get(catalog)
    if (entry is None or entry.class_id != device.class_id or entry.admission_id is not None
        or not entry.onboarding_source_ref or not entry.size_bytes
        or re.fullmatch(r"sha256:[a-f0-9]{64}", entry.file_hash or "") is None
        or not runtime_image_ok(entry.image_ref)
        or not entry.advertised_context or not 512 <= entry.advertised_context <= 131072):
        raise HTTPException(409, "Core suite requires complete immutable model/runtime/context inputs")
    return sustained_binding(device.tenant_id, device, entry, protocol)


async def may_establish_reference(device):
    from hypermesh_service.managed_lab_fixture import matches
    from hypermesh_service.domain.models import SellState

    # Rechecked at result acceptance. Never approve a shape for other devices.
    if matches(device):
        return bool(device.lab and device.hardware_shape_signature
                    and device.path_a.intake_result == "accepted"
                    and device.role == PlaneRole.HOST and offers_model_lease(device.host_type)
                    and device.sell_state in (SellState.NA, SellState.SELLING)
                    and not device.selling_held and not device.reboot_required
                    and not placement_blocked(device))
    signature = device.hardware_shape_signature
    if not signature:
        return device.lab
    from hypermesh_service.certification_shape_registry import approved
    return (device.path_a.approved_shape_signature == signature
            and await approved(device.tenant_id, signature))


async def reference(program, device, pins):
    protocol = pins["measurement_protocol"]
    raw = await program.envelope_for(tenant_id=device.tenant_id, class_id=device.class_id,
        catalog_id=pins["catalog_id"], measurement_protocol=protocol)
    if raw is None:
        return None
    if (raw.get("measurement_protocol") != protocol or raw.get("measurement_verified") is not True
        or raw.get("fit") is not True or raw.get("file_hash") != pins["file_hash"]
        or raw.get("runtime") != pins["runtime"] or raw.get("context") != pins["context_tokens"]
        or (raw.get("measurement") or {}).get("image_ref") != pins["image_digest"]):
        raise HTTPException(409, "Sustained reference does not match the configured model/runtime/context")
    if protocol == SERIES_PROTOCOL:
        from pydantic import ValidationError

        try:
            series = SeriesMeasurement.model_validate(raw["measurement"])
            summary = series.summary()
            valid = (raw.get("measurement_summary") == summary
                and math.isclose(float(raw["decode_tok_s"]), summary["median_tok_s"], rel_tol=1e-9)
                and series.context_prompt_tokens + series.context_generated_tokens == pins["context_tokens"]
                and isinstance(raw.get("revision"), str)
                and re.fullmatch(r"[a-f0-9]{64}", raw["revision"]) is not None)
        except (ValidationError, KeyError, TypeError, ValueError):
            valid = False
        if not valid:
            raise HTTPException(409, "Verified series reference lacks a matching measurement and revision")
    return raw


async def renew(store, device, *, now, program, prefer_series=False):
    from hypermesh_service.program_client import pick_core_suite
    if (not device.enrolled or device.path_a.intake_result != "accepted" or device.archived_at is not None or device.role is not PlaneRole.HOST
        or not offers_model_lease(device.host_type) or not device.observed_environment_hash or placement_blocked(device) or occupied_for_certification(store, device)):
        return None
    _, catalog = await pick_core_suite(program, tenant_id=device.tenant_id, class_id=device.class_id)
    jobs = store.jobs_for(device.tenant_id)
    for pending in list(jobs.values()):
        if pending.device_id != device.id or pending.kind not in {JobKind.PATH_B, JobKind.COMPACT_CERT} or pending.status is not JobStatus.PENDING:
            continue
        if pending.suite_id in SUSTAINED_PROTOCOLS and pending.lab_binding != binding(
            store, device, catalog, pending.suite_id,
        ):
            # Replaced inputs cannot yield a current measurement. Retire the
            # assignment without treating obsolete work as a host failure.
            jobs[pending.id] = pending.model_copy(update={"status": JobStatus.FAILED,
                "completed_at": now, "result_effects_completed_at": now,
                "dispatch_skip_reason": "Certification inputs changed before completion"})
            continue
        return pending
    protocol = PROTOCOL
    pins = binding(store, device, catalog)
    ref = None
    health = store.device_health_for(device.tenant_id).get(device.id)
    if prefer_series and capable_health(device, health, now):
        series_pins = binding(store, device, catalog, SERIES_PROTOCOL)
        try:
            ref = await reference(program, device, series_pins)
        except RuntimeError:
            # Older reference owners return an unsupported query response.
            pass
        else:
            if ref is not None or await may_establish_reference(device):
                protocol, pins = SERIES_PROTOCOL, series_pins
        if protocol == PROTOCOL and any(
            job.device_id == device.id and job.suite_id == SERIES_PROTOCOL
            and job.status is JobStatus.PASSED for job in jobs.values()
        ):
            return None
    if certification_current(device, now=now) and any(j.device_id == device.id and j.suite_id == protocol
        and j.lab_binding == pins and j.status is JobStatus.PASSED and j.environment_hash == device.observed_environment_hash
        and j.completed_at == device.last_path_b_at for j in jobs.values()):
        return None
    from hypermesh_service.certification_convergence import retry_backoff_ready

    if not retry_backoff_ready(device, jobs, now=now):
        return None
    if protocol == PROTOCOL:
        ref = await reference(program, device, pins)
    if ref is None and not await may_establish_reference(device):
        return None
    kind = JobKind.PATH_B if ref is None else JobKind.COMPACT_CERT
    key = hashlib.sha256(canonical(pins)).hexdigest()
    identity = uuid.uuid5(device.id, f"{protocol}:{key}:{device.environment_changed_at}:{int(now.timestamp())//300}")
    if identity in jobs:
        return jobs[identity]
    policy = await snapshot_series_policy(store, device, pins) if protocol == SERIES_PROTOCOL else None
    if policy is not None and ref is not None:
        policy = {**policy, "class_reference": series_reference_facts(ref)}
    job = CertJob(id=identity, tenant_id=device.tenant_id, device_id=device.id,
        kind=kind, suite_id=protocol, catalog_id=catalog, environment_hash=device.observed_environment_hash,
        created_at=now, lab_binding=pins, certification_policy=policy,
        source_ref=pins["source_ref"], size_bytes=pins["size_bytes"],
        file_hash=pins["file_hash"], image_ref=pins["image_digest"], runtime=pins["runtime"])
    jobs[job.id] = job
    return job


async def automatic_renew(store, device, *, now, program, prefer_series=False):
    try:
        return await renew(store, device, now=now, program=program, prefer_series=prefer_series)
    except (HTTPException, RuntimeError, TypeError):
        # Owner outages must not make a healthy new executable fail startup.
        # Its new inventory remains uncertified until this queued work succeeds.
        log.warning("Sustained certification awaits compatible program/configuration device=%s", device.id)
        return None


@router.post("/lab/soaks/sustained-decode")
async def queue_soak(request: Request, body: SoakRequest):
    from hypermesh_service.interfaces.api.routes import _store, _program, require_internal_settle, require_tenant_id
    from hypermesh_service.program_client import pick_core_suite
    require_internal_settle(request)
    tenant = require_tenant_id(request)
    store, program = _store(request), _program(request)
    _, catalog = await pick_core_suite(program, tenant_id=tenant, class_id=body.class_id)
    if catalog != body.catalog_id:
        raise HTTPException(409, "Only the declared core-suite model may be benchmarked automatically")
    for device in store.devices_for(tenant).values():
        if device.class_id != body.class_id or not device.lab or not capable(store, device):
            continue
        with certification_slot(store, device):
            device = store.devices_for(tenant)[device.id]
            job = await renew(store, device, now=datetime.now(UTC), program=program, prefer_series=False)
            if job is not None and job.suite_id == PROTOCOL:
                return {"measurement_protocol": PROTOCOL, "job_id": job.id, "device_id": device.id}
    raise HTTPException(409, "No idle capable lab host is ready for this qualification")


def current_series_policy():
    from hypermesh_service.envelope_band import DECODE_TOLERANCE, SERIES_MAX_RELATIVE_SPREAD, THERMAL_SLACK_C

    return {"revision": "v3-default-v1", "source": "default",
            "decode_lower_tolerance": DECODE_TOLERANCE,
            "max_relative_spread": SERIES_MAX_RELATIVE_SPREAD,
            "thermal_slack_c": THERMAL_SLACK_C}


def series_policy_profile(device, pins):
    return {"class_id": device.class_id, **{key: pins.get(key) for key in (
        "hardware_shape_signature", "measurement_protocol", "catalog_id",
        "context_tokens", "runtime", "file_hash", "image_digest",
    )}}


def series_policy_key(device, pins):
    return hashlib.sha256(canonical(series_policy_profile(device, pins))).hexdigest()


async def snapshot_series_policy(store, device, pins):
    from hypermesh_service.onboarding_certification import transaction
    from hypermesh_service.persist import MemoryPersistSession
    from hypermesh_service.threshold_policy import snapshot_policy

    limits = current_series_policy()
    if isinstance(store._persist, MemoryPersistSession):
        return limits
    async with transaction(device.tenant_id) as session:
        return await snapshot_policy(session, device.tenant_id, series_policy_profile(device, pins), limits)


def series_policy(job):
    return job.certification_policy if job.certification_policy is not None else current_series_policy()


def series_stable(measurement, job):
    summary = measurement.summary()
    return summary["spread_tok_s"] <= series_policy(job)["max_relative_spread"] * summary["median_tok_s"]


def series_reference_facts(raw):
    return {"revision": raw["revision"], "decode_tok_s": float(raw["decode_tok_s"]),
            "thermal_c": raw.get("thermal_c")}


def stored_result_for_wire(result):
    measurement = result.get("measurement")
    if not isinstance(measurement, dict):
        return result
    return {**result, "measurement": stored_image_to_wire(measurement)}


async def band(store, device, job, program):
    from hypermesh_service.envelope_band import within_class_band
    data = job.certification_evidence or {}
    body = Result.model_validate(stored_result_for_wire(data.get("result", {})))
    raw = (data.get("class_reference") if body.measurement_protocol == SERIES_PROTOCOL
           else await reference(program, device, job.lab_binding))
    if raw is None:
        return False, "no sustained class reference"
    if body.measurement_protocol == SERIES_PROTOCOL:
        from hypermesh_service.envelope_band import DECODE_OUTSIDE, THERMAL_OUTSIDE

        policy = series_policy(job)
        reference_rate = raw["decode_tok_s"]
        if body.measurement.rate < reference_rate * (1 - policy["decode_lower_tolerance"]):
            return False, DECODE_OUTSIDE
        if body.thermal_c is not None and raw["thermal_c"] is not None and body.thermal_c > raw["thermal_c"] + policy["thermal_slack_c"]:
            return False, THERMAL_OUTSIDE
        return True, ""
    verdict = within_class_band(decode_tok_s=body.measurement.rate, thermal_c=body.thermal_c,
        envelope=SimpleNamespace(decode_tok_s=raw.get("decode_tok_s"), thermal_c=raw.get("thermal_c")))
    return verdict.ok, verdict.reason


@router.post("/agent/certification/sustained-result")
async def report(request: Request, body: Result):
    from hypermesh_service.interfaces.api.routes import _store, _program, _payment, _require_device_auth
    from hypermesh_service.leases import apply_job_result
    from hypermesh_service.scorecard import record_scorecard
    store, program = _store(request), _program(request)
    device = await _require_device_auth(request, store, body.device_id, allow_recertification=True)
    with certification_slot(store, device):
        device = store.devices_for(device.tenant_id)[device.id]
        if device.path_a.intake_result != "accepted":
            raise HTTPException(403, "Host intake must be accepted before certification")
        job = store.jobs_for(device.tenant_id).get(body.job_id)
        if (job is None or job.device_id != device.id or job.suite_id != body.measurement_protocol
            or job.environment_hash != body.environment_hash or device.observed_environment_hash != body.environment_hash
            or job.lab_binding != binding(store, device, job.catalog_id, body.measurement_protocol)
            or (device.environment_changed_at is not None and job.created_at < device.environment_changed_at)):
            raise HTTPException(409, "Sustained result does not match current assigned qualification")
        pins = job.lab_binding
        if body.passed:
            measured = body.measurement
            if (body.file_hash != pins["file_hash"] or measured.image_ref != pins["image_digest"]
                or measured.context_prompt_tokens + measured.context_generated_tokens != pins["context_tokens"]
                or measured.context_generated_tokens != 16
                or (isinstance(measured, Measurement) and measured.decode_tokens != 64)):
                raise HTTPException(409, "Measurement counts and pins differ from the assigned protocol")
            if (job.kind is JobKind.PATH_B and job.result_effects_completed_at is None
                    and not await may_establish_reference(device)):
                raise HTTPException(403, "The current approved hardware shape is required for a class reference")
        optional_runtime_fields = ("runtime_image_id", "runtime_manifest_digest", "jetson_l4t_release")
        result = body.model_dump(mode="json", by_alias=True, exclude={
            field for field in optional_runtime_fields if getattr(body, field) is None
        })
        saved = job.certification_evidence
        if saved is not None and saved.get("result") != result:
            raise HTTPException(409, "Qualification already has a different immutable result")
        if saved is None:
            if job.status is not JobStatus.PENDING:
                raise HTTPException(409, "Qualification is no longer pending")
            saved = {"result":result, "measured_at":datetime.now(UTC).isoformat()}
            if isinstance(body.measurement, SeriesMeasurement):
                saved["measurement_summary"] = body.measurement.summary()
                assigned_reference = series_policy(job).get("class_reference")
                if assigned_reference is not None:
                    saved["class_reference"] = assigned_reference
            job = job.model_copy(update={"certification_evidence":saved})
            store.jobs_for(device.tenant_id)[job.id] = job
        if job.result_effects_completed_at is not None:
            tag_completed(store, device, job)
            return {"job_id":job.id, "status":job.status}
        passed = body.passed
        series = isinstance(body.measurement, SeriesMeasurement)
        if passed and series and job.status is JobStatus.PENDING and not series_stable(measured, job):
            passed = False
            job = job.model_copy(update={"dispatch_skip_reason": "Certification rejected: unstable decode samples"})
            store.jobs_for(device.tenant_id)[job.id] = job
        if passed and job.status is JobStatus.PENDING:
            if series and job.kind is JobKind.COMPACT_CERT and "class_reference" not in saved:
                raw = await reference(program, device, pins)
                if raw is None:
                    raise HTTPException(503, "Verified series reference must be available for comparison")
                saved = {**saved, "class_reference": series_reference_facts(raw)}
                job = job.model_copy(update={"certification_evidence": saved})
                store.jobs_for(device.tenant_id)[job.id] = job
            if job.kind is JobKind.PATH_B:
                published = await program.record_envelope(tenant_id=device.tenant_id, class_id=device.class_id,
                    catalog_id=job.catalog_id, file_hash=pins["file_hash"], runtime=pins["runtime"],
                    quant=pins["quant"], context=pins["context_tokens"], fit=True,
                    decode_tok_s=measured.rate, thermal_c=body.thermal_c,
                    lab_job_id=job.id, lab_device_id=device.id, lab_origin="qualification",
                    measured_at=datetime.fromisoformat(saved["measured_at"]),
                    binding_sha256=hashlib.sha256(canonical(pins)).hexdigest(),
                    if_absent=True, measurement_protocol=body.measurement_protocol, measurement=measured.model_dump())
                if series or not published:
                    raw = await reference(program, device, pins)
                    if raw is None:
                        raise HTTPException(503, "Verified sustained reference publication must be retried")
                    if series and "class_reference" not in saved:
                        saved = {**saved, "class_reference": series_reference_facts(raw)}
                        job = job.model_copy(update={"certification_evidence": saved})
                        store.jobs_for(device.tenant_id)[job.id] = job
                    if published:
                        passed, reason = True, ""
                    else:
                        passed, reason = await band(store, device, job, program)
                    if not passed:
                        job = job.model_copy(update={"dispatch_skip_reason": f"Certification rejected: {reason}"})
                        store.jobs_for(device.tenant_id)[job.id] = job
            record_scorecard(store, device.tenant_id, device, catalog_id=job.catalog_id,
                image_hash=body.file_hash, runtime=pins["runtime"], prompt_pack=body.measurement_protocol,
                sample_ms=measured.decode_elapsed_ms, decode_tok_s=measured.rate, sustained=True,
                thermal_c=body.thermal_c, image_ref=measured.image_ref, tag_catalog=False,
                environment_hash=body.environment_hash, certification_job_id=job.id)
        completed = await apply_job_result(store, device.tenant_id, job, passed=passed,
            image_hash=body.file_hash, environment_hash=body.environment_hash,
            result_device_id=device.id, program=program, payment=_payment(request))
        tag_completed(store, device, completed)
        return {"job_id":completed.id, "status":completed.status}


def tag_completed(store, device, job):
    from hypermesh_service.scorecard import _tag_catalog, catalog_authorized, refresh_catalog_tokens
    if job.status is JobStatus.PASSED and job.kind is JobKind.PATH_B:
        sample = next((r for r in store.scorecards_for(device.tenant_id).values()
                       if r.certification_job_id == job.id), None)
        if sample is not None and catalog_authorized(store, device.tenant_id, sample):
            _tag_catalog(store, device.tenant_id, sample)
            refresh_catalog_tokens(store, device.tenant_id, sample.catalog_id, incoming_qualifies=True)
