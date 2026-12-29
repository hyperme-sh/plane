"""Read one active assignment for an independently authenticated verifier."""
import os
import secrets
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import and_, select

from hypermesh_service.benchmark_matrix import checked_image
from hypermesh_service.credential_guard import check_strength, guard_credential
from hypermesh_service.fleet_benchmarks import model_blocked, postponed
from hypermesh_service.lab_hosts import configured_network, transaction
from hypermesh_service.models import (
    FleetPlan, FleetTarget, HypermeshCatalogEntry as Catalog, HypermeshDevice as Device,
    HypermeshJob as Job, HypermeshLabHostDesignation as Receipt, HypermeshLease as Lease,
)

CREDENTIAL_SETTING = "PLANE_ORACLES_ASSIGNMENT_TOKEN"


def authorize(request, body):
    secret = os.getenv(CREDENTIAL_SETTING, "")
    check_strength(secret)
    guard_credential(secret, CREDENTIAL_SETTING)
    headers = request.headers.getlist("authorization")
    if len(headers) != 1 or not secrets.compare_digest(headers[0].encode(), f"Bearer {secret}".encode()):
        raise HTTPException(403, "Assignment verifier required")
    if (body.network != configured_network()
            or body.environment != os.getenv("PLANE_ORACLES_ASSIGNMENT_ENVIRONMENT")
            or str(body.tenant_id) != os.getenv("PLANE_ORACLES_ASSIGNMENT_TENANT")):
        raise HTTPException(403, "Assignment scope unavailable")


def active_query(body, now):
    tenant, device = body.tenant_id, body.device_id
    latest = select(Receipt.sequence).where(
        Receipt.tenant_id == tenant, Receipt.device_id == device,
    ).order_by(Receipt.sequence.desc()).limit(1).correlate(None).scalar_subquery()
    return (select(Job, Device, FleetPlan, Catalog.benchmark_revision, Lease.id)
            .select_from(Job)
            .join(Device, and_(Device.id == Job.device_id, Device.tenant_id == tenant))
            .join(Receipt, Receipt.sequence == latest)
            .join(FleetTarget, and_(
                FleetTarget.tenant_id == tenant, FleetTarget.network == body.network,
                FleetTarget.device_id == device, FleetTarget.job_id == Job.id,
                FleetTarget.owner_id == Device.host_org_id, FleetTarget.state == "running"))
            .join(FleetPlan, and_(
                FleetPlan.tenant_id == tenant, FleetPlan.network == body.network,
                FleetPlan.id == FleetTarget.plan_id, FleetPlan.kind == "benchmark",
                FleetPlan.cancelled_at.is_(None)))
            .join(Catalog, and_(Catalog.tenant_id == tenant, Catalog.catalog_id == Job.catalog_id))
            .join(Lease, and_(Lease.tenant_id == tenant, Lease.device_id == device,
                              Lease.status == "active", Lease.self_use.is_(True),
                              Lease.catalog_id == Job.catalog_id))
            .where(Job.tenant_id == tenant, Job.id == body.job_id, Job.device_id == device,
                   Job.status == "pending", Job.kind == "compact_cert", Job.until > now,
                   Device.lab.is_(True), Receipt.lab.is_(True), Receipt.created_at <= Job.created_at))


def current(job, device, plan, revision, lease_id, now):
    b = job.lab_binding or {}
    return bool(
        revision and b.get("approval") and job.until > now and not postponed(device)
        and b.get("network") == plan.network and b.get("fleet_plan_id") == str(plan.id)
        and b.get("benchmark_lease_id") == str(lease_id)
        and b.get("model_revision") == str(revision) == plan.terms["action"]["revision_id"]
        and b.get("owner_id") == str(device.host_org_id)
        and b.get("class_id") == device.class_id
        and b.get("hardware_shape_signature") == device.hardware_shape_signature
        and job.environment_hash == device.observed_environment_hash
    )


def evidence(body, job):
    from hypermesh_service.native_certification import runtime_policy
    b = job.lab_binding
    return dict(
        purpose="plane-fleet-benchmark-v1", environment=body.environment, network=b["network"],
        tenant_id=job.tenant_id, device_id=job.device_id, job_id=job.id, expires_at=job.until,
        environment_hash=job.environment_hash, class_id=b["class_id"], catalog_id=job.catalog_id,
        suite_id=job.suite_id, runtime=job.runtime, image_ref=job.image_ref,
        revision_id=b["model_revision"], file_hash=job.file_hash, artifact=b.get("artifact"),
        backend=b["backend"], approval=b["approval"],
        collector_commit=(runtime_policy().collector_commit
                          if job.runtime == "metal" and "runtime_sha256" in b["approval"] else None),
    )


async def authenticate_machine(session, body, device):
    from hypermesh_service.models import HypermeshHostRegistration as Registration
    from hypermesh_service.machine_identity import legacy_snapshot, access_allowed
    from hypermesh_service.host_onboarding import authenticated_snapshot, OnboardingCheck

    registration = await session.scalar(select(Registration.id).where(
        Registration.tenant_id == body.tenant_id, Registration.device_id == device.id,
    ))
    if registration is None:
        await legacy_snapshot(session, body.tenant_id, device, None)
        if not await access_allowed(body.tenant_id, device.id, device.id, body.machine_digest):
            raise HTTPException(401, "Machine token expired or revoked")
    else:
        proof = OnboardingCheck(protocol_version=1, request_id=registration,
                                device_id=device.id, nonce="0" * 64)
        await authenticated_snapshot(session, body.tenant_id, "msi:" + body.machine_digest, proof)


async def lookup(request, body):
    authorize(request, body)
    async with transaction(body.tenant_id) as session:
        row = (await session.execute(active_query(body, datetime.now(UTC)))).first()
        if row and current(*row, datetime.now(UTC)):
            job, device = row[:2]
            checked_image(job.runtime, job.image_ref, job.lab_binding["approval"])
            if not await model_blocked(session, body.tenant_id, body.network, device, job.catalog_id):
                if body.machine_digest:
                    await authenticate_machine(session, body, device)
                return evidence(body, job) | {"machine_verified": bool(body.machine_digest)}
    raise HTTPException(404, "No active fleet assignment")
