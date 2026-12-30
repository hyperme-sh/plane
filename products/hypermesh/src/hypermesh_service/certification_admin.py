"""Live, tenant-scoped certification administration; never simulated host state."""
from collections import defaultdict
from datetime import UTC, datetime, timedelta
import re
import uuid

from fastapi import APIRouter, HTTPException, Query, Request, Response
from sqlalchemy import String, and_, cast, func, select

from hypermesh_service import onboarding_certification as cert
from hypermesh_service.domain.models import placement_blocked
from hypermesh_service.envelope_band import DECODE_TOLERANCE, SERIES_MAX_RELATIVE_SPREAD, THERMAL_SLACK_C
from hypermesh_service.lab_qualification import PURPOSE, operator, qualification_manifest
from hypermesh_service.models import HypermeshCatalogEntry, HypermeshHardwareClass, HypermeshHostRegistration, HypermeshDevice, HypermeshDeviceHealth, HypermeshJob, HypermeshLease, HypermeshOnboardingRun
from hypermesh_service.strix_vulkan import VULKAN_CLASSES
from hypermesh_service.threshold_suggestions import native_calibration_summary

router = APIRouter(prefix="/hypermesh/host-qualification", tags=["certification-administration"])


def aware(value):
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


def series_calibration_summary(device, job):
    from pydantic import ValidationError

    from hypermesh_service.runtime_images import stored_image_to_wire
    from hypermesh_service.sustained_certification import SERIES_PROTOCOL, SeriesMeasurement, series_policy_key

    environment = device.observed_environment_hash
    changed_at = aware(getattr(device, "environment_changed_at", None))
    if (getattr(job, "suite_id", None) != SERIES_PROTOCOL
            or job.device_id != device.id or not job.result_effects_completed_at
            or job.status not in {"passed", "failed"} or not environment
            or job.environment_hash != environment
            or (changed_at is not None and aware(job.created_at) < changed_at)):
        return None
    binding = job.lab_binding or {}
    shape = binding.get("hardware_shape_signature")
    if (not shape or shape != device.hardware_shape_signature
            or binding.get("catalog_id") != job.catalog_id
            or binding.get("environment_hash") != environment):
        return None
    saved = job.certification_evidence or {}
    result = saved.get("result") or {}
    if (result.get("measurement_protocol") != SERIES_PROTOCOL
            or result.get("device_id") != str(device.id)
            or result.get("job_id") != str(job.id)
            or result.get("environment_hash") != environment
            or result.get("file_hash") != binding.get("file_hash")):
        return None
    try:
        measurement = SeriesMeasurement.model_validate(stored_image_to_wire(result.get("measurement") or {}))
    except ValidationError:
        return None
    if (measurement.image_ref != binding.get("image_digest")
            or measurement.context_prompt_tokens + measurement.context_generated_tokens != binding.get("context_tokens")):
        return None
    summary = measurement.summary()
    if saved.get("measurement_summary") != summary:
        return None
    assigned_policy = getattr(job, "certification_policy", None)
    reference = saved.get("class_reference") or {}
    revision = reference.get("revision")
    rate = reference.get("decode_tok_s")
    matched_reference = None
    if (isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{64}", revision)
            and type(rate) in (int, float) and 0 < rate <= 64000):
        matched_reference = {"revision": revision, "decode_tok_s": rate}
    return {
        "assigned_limits": {k: v for k, v in assigned_policy.items() if k != "class_reference"} if assigned_policy else None,
        "profile_key": series_policy_key(device, binding) if assigned_policy else None,
        "protocol": SERIES_PROTOCOL,
        "shape_signature": shape,
        "catalog_id": job.catalog_id,
        "kind": job.kind,
        "runtime_image": measurement.image_ref,
        "context_tokens": binding["context_tokens"],
        "measurement_summary": summary,
        "class_reference": matched_reference,
        "current_limits": {
            "decode_lower_tolerance": DECODE_TOLERANCE,
            "max_relative_spread": SERIES_MAX_RELATIVE_SPREAD,
            "thermal_slack_c": THERMAL_SLACK_C,
        },
    }


def host_status(device, benchmark=None, job=None, *, now=None, pending_work=False, live_lease=False, planned_work=False, plan=None, class_available=True, registration_complete=True, health=None):
    now = now or datetime.now(UTC)
    heartbeat = aware(device.last_heartbeat_at)
    fresh = heartbeat is not None and timedelta(0) <= now-heartbeat <= timedelta(minutes=2)
    build = None
    if fresh and health is not None and aware(health.received_at) == heartbeat:
        build = {"commit": health.build_commit, "number": health.build_number,
                 "version": health.build_version, "channel": health.build_channel}
    accepted = aware(device.last_path_b_at) if device.path_b_state == "green" and device.observed_environment_hash and device.observed_environment_hash == device.certified_environment_hash else None
    expiry = None
    matches = bool(device.observed_environment_hash and
                   device.observed_environment_hash == device.certified_environment_hash)
    current = bool(device.path_b_state == "green" and matches and accepted and
                   accepted <= now)
    supported = device.class_id in ("agx-large", "nx-volume")
    native_mac = device.class_id == "darwin-arm64-lab"
    native_vulkan = device.class_id in VULKAN_CLASSES
    current = current and (supported or native_mac or native_vulkan)
    planned = planned_work or plan is not None or bool(benchmark and benchmark.state == "planned" and aware(benchmark.expires_at) > now)
    busy = live_lease or device.loaded_instance_state != "none" or bool(device.loaded_catalog_id)
    pending = pending_work or (job is not None and job.status == "pending")
    blockers = []
    measurement_blockers = []
    model_host = getattr(device,"role",None)=="host" and getattr(device,"host_type",None)=="model"
    if not registration_complete:
        measurement_blockers.append("A completed owner registration bound to this device is required for server-managed measurements. Continue the existing host enrollment.")
    if not class_available:
        measurement_blockers.append("The hardware class is not configured in this network.")
    if not model_host:
        measurement_blockers.append("This enrollment is not a model host.")
    if getattr(device,"lab",False):
        measurement_blockers.append("This lab-designated device uses the separate lab workflow.")
    if native_mac:
        blockers.append("Native Mac certificates use the host CLI; remote windows and activation remain unavailable.")
    elif native_vulkan:
        blockers.append("Use the host CLI for native Vulkan certification.")
    elif not supported:
        blockers.append("This class has no control-plane certificate evaluator yet. Local measurements are not a certificate.")
    if not fresh:
        blockers.append("Host heartbeat is missing or stale. Continue setup on the host before requesting remote work.")
    if busy:
        blockers.append("An existing lease or loaded model must finish before certification.")
    if placement_blocked(device):
        blockers.append("A scheduling hold is active. Inspect its existing certification or maintenance window.")
    if planned:
        blockers.append("An authorized host measurement run is awaiting execution or submission. Finish it before requesting other work.")
    if pending:
        blockers.append("An agent job is already pending; inspect its dispatch status.")
    if device.sell_state not in ("paused", "n/a", "selling"):
        blockers.append("Resolve the draining or off state before opening a certification window.")
    if not current and supported and not pending:
        blockers.append("A current host certificate still requires an accepted compact measurement, even after benchmark approval.")
    return {
        "device_id": str(device.id), "host_name": device.host_name,
        "class_id": device.class_id, "certification_state": device.path_b_state,
        "certificate_current": current, "certified_at": accepted,
        "certificate_expires_at": expiry, "inventory_matches": matches,
        "heartbeat_at": heartbeat, "heartbeat_fresh": fresh, "host_build": build,
        "sell_state": device.sell_state,
        "measurement_blockers": measurement_blockers,
        "measurement_supported": supported and not measurement_blockers and not planned,
        "request_supported": supported and model_host and class_available and fresh and not busy and not pending and not planned and
                             not placement_blocked(device) and device.sell_state in ("paused", "n/a", "selling"),
        "blockers": blockers,
        "active_plan": None if plan is None else {"run_id": str(plan.id),
            "purpose": plan.manifest.get("purpose") or "host-certification",
            "catalog_id": plan.manifest.get("catalog_id"),
            "expires_at": plan.expires_at},
        "benchmark": None if benchmark is None else {
            "run_id": str(benchmark.id), "state": benchmark.state,
            "decision": "approved" if benchmark.approved_at and benchmark.state == "passed" else
                        "rejected" if benchmark.approved_at else "pending",
            "approved_at": benchmark.approved_at, "catalog_id": benchmark.manifest.get("catalog_id"),
            "completed_at": benchmark.completed_at,
        },
        "latest_job": None if job is None else {
            "job_id": str(job.id), "status": job.status, "created_at": job.created_at,
            "completed_at": job.completed_at, "dispatch_reason": job.dispatch_skip_reason,
            "result_effects_completed_at": job.result_effects_completed_at,
            "series_calibration": series_calibration_summary(device, job),
            "native_calibration": native_calibration_summary(device, job),
        },
    }


def latest_ids(model, tenant, devices, *conditions, per_device=1):
    ranked = select(model.id, func.row_number().over(
        partition_by=model.device_id, order_by=(model.created_at.desc(), model.id.desc())
    ).label("position")).where(model.tenant_id == tenant,
                              model.device_id.in_(devices), *conditions).subquery()
    return select(ranked.c.id).where(ranked.c.position <= per_device)


def measurement_history(device, jobs, now):
    from hypermesh_service.native_certification import PROTOCOL, VULKAN_PROTOCOL

    history = []
    for job in jobs:
        status = job.status
        if status == "pending":
            coverage = "pending"
        elif (not job.environment_hash or job.environment_hash != device.observed_environment_hash
              or (device.environment_changed_at and aware(job.created_at) < aware(device.environment_changed_at))):
            coverage = "incompatible_environment"
        elif job.completed_at is None or aware(job.completed_at) < now - timedelta(days=30):
            coverage = "stale"
        else:
            coverage = "current_environment"
        history.append({
            "job_id": str(job.id), "status": status,
            "protocol": job.runtime if job.runtime in {PROTOCOL, VULKAN_PROTOCOL} else job.suite_id,
            "catalog_id": job.catalog_id, "completed_at": job.completed_at,
            "coverage": coverage,
        })
    return history


def reserved_device_ids(tenant, devices):
    return select(HypermeshLease.device_id).where(
        HypermeshLease.tenant_id == tenant, HypermeshLease.device_id.in_(devices),
        HypermeshLease.status.notin_(cert.INACTIVE_TERMINAL_LEASE_STATUSES)).distinct()


def last_result(tenant, devices):
    job = HypermeshJob
    return latest_ids(job, tenant, devices, job.kind.in_(("compact_cert", "path_b")),
                      job.status.in_(("passed", "failed")))


def fleet_count_query(tenant, now):
    from hypermesh_service.recertification import certified_seller_filter

    device = HypermeshDevice
    online = and_(device.last_heartbeat_at >= now - timedelta(minutes=2),
                  device.last_heartbeat_at <= now)
    job = HypermeshJob
    result_ids = last_result(tenant, select(device.id).where(device.tenant_id == tenant).correlate(None))
    failures = select(job.device_id).where(job.id.in_(result_ids), job.status == "failed",
                                           job.dispatch_skip_reason.startswith("unbenchable:"))
    return select(
        func.count().label("total"),
        *(func.count().filter(online, device.sell_state == state)
          for state in ("paused", "draining", "off", "n/a")),
        func.count().filter(online, device.id.in_(failures)),
        func.count().filter(online).label("online"),
        func.count().filter(online, certified_seller_filter(device, now)).label("selling"),
    ).where(device.tenant_id == tenant, device.enrolled.is_(True),
            device.archived_at.is_(None))


@router.get("/hosts")
async def hosts(request: Request, response: Response, after: uuid.UUID | None = None,
                limit: int = Query(default=50, ge=1, le=100)):
    """Report certificate, benchmark and dispatch separately; GET never enqueues work."""
    cert.headers(response)
    tenant, _ = operator(request)
    async with cert.transaction(tenant) as session:
        query = select(HypermeshDevice).where(HypermeshDevice.tenant_id == tenant,
            HypermeshDevice.enrolled.is_(True), HypermeshDevice.archived_at.is_(None))
        if after is not None:
            query = query.where(HypermeshDevice.id > after)
        devices = list((await session.scalars(query.order_by(HypermeshDevice.id).limit(limit+1))).all())
        page = devices[:limit]
        ids = [d.id for d in page]
        benchmarks, jobs, health = {}, {}, {}
        results = {}
        recent_jobs = defaultdict(list)
        pending_devices, leased_devices, plans = set(), set(), {}
        available_classes, registered_devices = set(), set()
        if ids:
            health_query = select(HypermeshDeviceHealth).where(
                HypermeshDeviceHealth.tenant_id == tenant, HypermeshDeviceHealth.device_id.in_(ids))
            health = {r.device_id: r for r in (await session.scalars(health_query)).all()}
            benchmark_query = select(HypermeshOnboardingRun).where(
                HypermeshOnboardingRun.tenant_id == tenant,
                HypermeshOnboardingRun.id.in_(latest_ids(HypermeshOnboardingRun, tenant, ids,
                    HypermeshOnboardingRun.manifest["purpose"].as_string() == PURPOSE)))
            benchmarks = {r.device_id: r for r in (await session.scalars(benchmark_query)).all()}
            job_query = select(HypermeshJob).where(HypermeshJob.tenant_id == tenant,
                HypermeshJob.id.in_(latest_ids(HypermeshJob, tenant, ids,
                    HypermeshJob.kind.in_(("compact_cert", "path_b")), per_device=10))
            ).order_by(HypermeshJob.created_at.desc(), HypermeshJob.id.desc())
            for row in (await session.scalars(job_query)).all():
                recent_jobs[row.device_id].append(row)
                jobs.setdefault(row.device_id, row)
            completed = select(HypermeshJob).where(HypermeshJob.tenant_id == tenant,
                HypermeshJob.id.in_(last_result(tenant, ids)))
            results = {r.device_id: r for r in (await session.scalars(completed)).all()}
            pending_devices = set((await session.scalars(select(HypermeshJob.device_id).where(
                HypermeshJob.tenant_id == tenant, HypermeshJob.device_id.in_(ids),
                HypermeshJob.status == "pending").distinct())).all())
            leased_devices = set((await session.scalars(reserved_device_ids(tenant, ids))).all())
            plans = {r.device_id: r for r in (await session.scalars(select(HypermeshOnboardingRun).where(
                    HypermeshOnboardingRun.tenant_id == tenant,
                    HypermeshOnboardingRun.id.in_(latest_ids(HypermeshOnboardingRun, tenant, ids,
                        HypermeshOnboardingRun.state == "planned",
                        HypermeshOnboardingRun.expires_at > datetime.now(UTC)))))).all()}
            available_classes = set((await session.scalars(select(HypermeshHardwareClass.class_id).where(
                HypermeshHardwareClass.tenant_id == tenant,
                HypermeshHardwareClass.class_id.in_({d.class_id for d in page})))).all())
            registered_devices = set((await session.scalars(select(HypermeshHostRegistration.device_id).join(
                HypermeshDevice, (HypermeshDevice.id == HypermeshHostRegistration.device_id) &
                    (HypermeshDevice.tenant_id == tenant) &
                    (cast(HypermeshHostRegistration.id, String) == HypermeshDevice.path_a["identity"].as_string())
            ).where(HypermeshHostRegistration.tenant_id == tenant,
                HypermeshHostRegistration.device_id.in_(ids),
                HypermeshHostRegistration.state == "completed").distinct())).all())
        model_rows = []
        if page:
            ranked_models = select(HypermeshCatalogEntry.id, func.row_number().over(
                partition_by=HypermeshCatalogEntry.class_id,
                order_by=HypermeshCatalogEntry.catalog_id).label("position")).where(
                    HypermeshCatalogEntry.tenant_id == tenant,
                    HypermeshCatalogEntry.class_id.in_({d.class_id for d in page}),
                    HypermeshCatalogEntry.format == "gguf",
                    HypermeshCatalogEntry.runtime == "nvidia",
                    HypermeshCatalogEntry.file_hash.is_not(None),
                    HypermeshCatalogEntry.onboarding_source_ref.is_not(None),
                    HypermeshCatalogEntry.image_ref.is_not(None),
                    HypermeshCatalogEntry.size_bytes > 0,
                    HypermeshCatalogEntry.advertised_context.between(512,131072)).subquery()
            model_rows = list((await session.scalars(select(HypermeshCatalogEntry).where(
                HypermeshCatalogEntry.tenant_id == tenant,
                HypermeshCatalogEntry.id.in_(select(ranked_models.c.id).where(ranked_models.c.position <= 25))
            ).order_by(HypermeshCatalogEntry.catalog_id))).all())
        models = []
        class_devices = {d.class_id: d for d in page}
        for entry in model_rows:
            try:
                qualification_manifest(entry, class_devices[entry.class_id], uuid.uuid4(), "pack-v1", "configuration-check")
            except HTTPException:
                continue
            models.append({"catalog_id": entry.catalog_id, "class_id": entry.class_id,
                "context_tokens": entry.advertised_context, "file_hash": entry.file_hash,
                "source_ref": entry.onboarding_source_ref, "image_ref": entry.image_ref})
        now = datetime.now(UTC)
        total, paused, draining, off, na, unbenchable, online, selling = (await session.execute(fleet_count_query(tenant, now))).one()
        from hypermesh_service.threshold_suggestions import cohort_digest, recent_suggestions, series_cohort_key

        calibrations = []
        hosts = [host_status(d, benchmarks.get(d.id), jobs.get(d.id), now=now,
                            pending_work=d.id in pending_devices, live_lease=d.id in leased_devices,
                            plan=plans.get(d.id), class_available=d.class_id in available_classes,
                            registration_complete=d.id in registered_devices, health=health.get(d.id))
                 for d in page]
        for device, row in zip(page, hosts, strict=True):
            result = results.get(device.id)
            if result and result.status == "failed" and (result.dispatch_skip_reason or "").startswith("unbenchable:"):
                row["certification_state"] = "unbenchable"
                row["unbenchable_reason"] = result.dispatch_skip_reason.split(":", 1)[1]
            row["recent_certification_jobs"] = measurement_history(device, recent_jobs[device.id], now)
            job = row["latest_job"]
            if job is None:
                continue
            calibration = job["series_calibration"] or job["native_calibration"]
            if calibration is None:
                continue
            if job["series_calibration"]:
                key = series_cohort_key(device, jobs[device.id], calibration)
            else:
                key = calibration["profile_key"], calibration["reference_rate"]
            if key is not None:
                calibrations.append((calibration, cohort_digest(key)))
        snapshots = await recent_suggestions(session, tenant, list({key for _, key in calibrations}), now)
        for calibration, key in calibrations:
            snapshot = snapshots.get(key)
            if snapshot is not None:
                calibration["suggestion"] = {k: v for k, v in snapshot.items() if k != "source_job_ids"}
        return {"observed_at": now, "measurement_models": models,
                "fleet_counts": {"selling": selling, "offline": total - online, "paused": paused,
                                 "draining": draining, "off": off, "n/a": na, "unbenchable": unbenchable},
                "hosts": hosts,
                "next_cursor": str(page[-1].id) if len(devices) > limit else None}
