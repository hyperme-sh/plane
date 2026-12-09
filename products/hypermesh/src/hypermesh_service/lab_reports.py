"""Measurement-owner validation and the purpose-specific signed HTTP contract."""
import hashlib
import hmac
import json
import re
from datetime import UTC, datetime, timedelta

PURPOSE = b"aiuditor.lab-envelope.v1\n"
SUSTAINED_PROTOCOLS = frozenset({"sustained-decode-v2", "sustained-decode-v3"})


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def binding_for_job(tenant, device, entry):
    """Freeze pins at queue time. A later catalog edit cannot rewrite the run."""
    if entry is None:
        return None
    return {**({"admission_id": str(entry.admission_id)}
        if entry.admission_id and entry.origin != "upload" else {}),
        "protocol_version": 1, "tenant_id": str(tenant), "device_id": str(device.id),
        "class_id": device.class_id, "catalog_id": entry.id, "file_hash": entry.file_hash,
        "quant": entry.quant, "runtime": entry.runtime, "image_digest": entry.image_ref,
        "environment_hash": device.observed_environment_hash,
        "source_ref": entry.onboarding_source_ref, "size_bytes": entry.size_bytes,
        "context_tokens": entry.advertised_context}


def sustained_binding(tenant, device, entry, protocol="sustained-decode-v2"):
    pins = {**binding_for_job(tenant, device, entry), "measurement_protocol": protocol}
    if device.hardware_shape_signature:
        pins["hardware_shape_signature"] = device.hardware_shape_signature
    return pins


def scorecard_authority(store, tenant, device, row):
    from hypermesh_service.domain.models import JobKind, JobStatus, PathBState
    job = store.jobs_for(tenant).get(row.certification_job_id)
    if job is not None and (job.lab_binding or {}).get("fleet_plan_id"):
        return None
    entry = store.catalog_for(tenant).get(row.catalog_id)
    if entry is not None and entry.admission_id is not None and entry.origin != "upload":
        return None
    approved_shape_reference = (
        job is not None and job.suite_id in SUSTAINED_PROTOCOLS
        and device.hardware_shape_signature is not None
        and device.path_a.approved_shape_signature == device.hardware_shape_signature
        and device.path_a.intake_result == "accepted"
    )
    if (not (device.lab or approved_shape_reference) or not device.enrolled or device.archived_at is not None
            or job is None or job.lab_binding is None or entry is None
            or job.tenant_id != tenant or row.tenant_id != tenant or device.tenant_id != tenant
            or job.kind is not JobKind.PATH_B or job.status is not JobStatus.PASSED
            or job.device_id != device.id or row.device_id != device.id
            or job.catalog_id != row.catalog_id or row.class_id != device.class_id
            or job.completed_at is None or job.completed_at != device.last_path_b_at
            or device.path_b_state is not PathBState.GREEN
            or job.environment_hash is None or job.environment_hash != row.environment_hash
            or device.observed_environment_hash != job.environment_hash
            or device.certified_environment_hash != job.environment_hash
            or row.sustained is not True or row.sample_ms is None or row.sample_ms <= 0
            or row.decode_tok_s is None or row.decode_tok_s <= 0):
        return None
    expected_binding = binding_for_job(tenant, device, entry)
    if job.suite_id in SUSTAINED_PROTOCOLS and expected_binding is not None:
        expected_binding = sustained_binding(tenant, device, entry, job.suite_id)
    if expected_binding != job.lab_binding:
        return None
    if (job.lab_binding["file_hash"] != row.image_hash
            or job.lab_binding["runtime"] != row.runtime
            or job.lab_binding["image_digest"] != row.image_ref
            or re.fullmatch(r"sha256:[a-f0-9]{64}", row.image_hash or "") is None):
        return None
    if not job.created_at <= row.recorded_at <= datetime.now(UTC) + timedelta(seconds=30):
        return None
    return {"lab_job_id": job.id, "lab_device_id": device.id, "lab_origin": "path_b",
            "binding_sha256": hashlib.sha256(canonical(job.lab_binding)).hexdigest(),
            "measured_at": row.recorded_at}


def signed_request(payload, key):
    content = canonical(payload)
    purpose = {
        2: b"aiuditor.lab-envelope.v2\n",
        3: b"aiuditor.lab-envelope.v3\n",
    }.get(payload.get("protocol_version"), PURPOSE)
    return content, hmac.new(key.encode(), purpose + content, hashlib.sha256).hexdigest()


def admission_assignment(job):
    """Queue and result share the exact frozen measurement-owner assignment."""
    binding = job.lab_binding
    if not binding or not binding.get("admission_id"):
        return None
    return {"protocol_version": 1, "tenant_id": str(job.tenant_id),
        "admission_id": binding["admission_id"], "job_id": str(job.id),
        "device_id": str(job.device_id), "class_id": binding["class_id"],
        "catalog_id": job.catalog_id, "file_hash": binding["file_hash"],
        "binding_sha256": hashlib.sha256(canonical(binding)).hexdigest(),
        "created_at": job.created_at.isoformat()}


def unbound_admission_job(store, tenant_id, job):
    """Detect unbound quarantine jobs without granting them report authority."""
    entry = store.catalog_for(tenant_id).get(job.catalog_id)
    return bool(not (job.lab_binding or {}).get("admission_id") and entry is not None
        and entry.admission_id is not None and entry.origin != "upload")
