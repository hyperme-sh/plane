"""Read-only TEST inventory for the startup consumers' two catalog targets."""
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
import logging
import os
import re
import sys
from uuid import UUID

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from hypermesh_service.catalog_pack import CATALOG_LLAMA_8B, CATALOG_LLAMA_8B_NX
from hypermesh_service.certified_pairs import certified_catalog_ids_by_device
from hypermesh_service.domain.models import HardwareClassId, PlaneRole, SellState
from hypermesh_service.fleet_health import attach_host_health, device_is_heartbeat_stale
from hypermesh_service.leases import list_renter_host_devices
from hypermesh_service.marketplace_fixture import CONTROL, CONTROL_ORG
from hypermesh_service.persist import MemoryPersistSession, SqlPersistSession
from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID
from hypermesh_service.startup_lease import ORG as STARTUP_ORG, TENANT as STARTUP_TENANT, database
from hypermesh_service.store import HypermeshStore

# Never expand the inventory to other tenants, even if the service
# marketplace setting drifts from the TEST fixture declaration.
TENANT = UUID("8f8e8d8c-7b6a-4a59-8c3d-2e1f0a9b8c7d")
PRIMARY = UUID("6e5ea9b8-0a17-56a2-8b33-ef4797ca2b04")
HOST_SUBJECT = "b5c6ec59-ffbd-5516-b65d-90fa3c14a7e1"
HOSTS = ("AGX64-1", "J4012-1", "MACMINI-1")
CATALOGS = (CATALOG_LLAMA_8B, CATALOG_LLAMA_8B_NX)
TABLES = ("devices", "device_health", "fleet_health_config", "classes", "catalog",
          "scorecards", "jobs", "leases", "tunnels")


@dataclass(frozen=True)
class CapacityScope:
    tenant: UUID
    organization: UUID
    catalog: str
    hardware: HardwareClassId


# No caller-supplied tenant, organization, catalog or device substitutions.
SCOPES = {
    "renter": CapacityScope(STARTUP_TENANT, STARTUP_ORG, CATALOG_LLAMA_8B, HardwareClassId.AGX_LARGE),
    "control": CapacityScope(UUID(CONTROL), UUID(CONTROL_ORG), CATALOG_LLAMA_8B_NX, HardwareClassId.NX_VOLUME),
}


def delegation_bindings(session, env):
    if (env.get("PLANE_TEST_MARKETPLACE_FIXTURE") != f"{TENANT},{PRIMARY}"
            or env.get("PLANE_TEST_GATEWAY_CONTROL") != f"{CONTROL},{CONTROL_ORG}"
            or MARKETPLACE_TENANT_ID != TENANT):
        return frozenset()
    # Only check the two declared recipients. Never load their device stores.
    bound = set()
    for scope in SCOPES.values():
        session.execute(text("SELECT set_config('app.current_tenant_id',:tid,true)"), {"tid": str(scope.tenant)})
        if session.scalar(text("""
            SELECT 1 FROM tenants t JOIN organizations o ON o.tenant_id=t.id
            WHERE t.id=:tenant AND t.is_active AND o.id=:org
        """), {"tenant": scope.tenant, "org": scope.organization}):
            bound.add(scope)
    return frozenset(bound)


class Inventory(MemoryPersistSession):
    """Detach placement from SQL while retaining native lab and benchmark holds."""

    def __init__(self, rows, reserved):
        super().__init__({name: {str(TENANT): rows[name]} for name in TABLES})
        self.reserved = reserved

    def reserved_lab_devices(self, tenant_id):
        if tenant_id != TENANT:
            raise ValueError("Unexpected tenant")
        return self.reserved


def tenant_state(session, tenant):
    active = session.scalar(text("SELECT is_active FROM tenants WHERE id=:tenant"), {"tenant": tenant})
    if active is None:
        return "absent"
    return "active" if active else "inactive"


def bindings(session, *, fleet=False):
    # load_rows_snapshot already scoped this transaction to the declared
    # marketplace. No cross-tenant device or membership searches.
    marketplace = tenant_state(session, TENANT) if MARKETPLACE_TENANT_ID == TENANT else "mismatch"
    if fleet:
        session.execute(text("SELECT set_config('app.current_tenant_id',:tid,true)"), {"tid": str(STARTUP_TENANT)})
        return {"marketplace": marketplace, "startup": tenant_state(session, STARTUP_TENANT)}
    primary = session.scalar(text("SELECT 1 FROM organizations WHERE tenant_id=:tenant AND id=:org"),
                             {"tenant": TENANT, "org": PRIMARY})
    org = session.scalar(text("""
        SELECT organization_id FROM host_organization_bindings
        WHERE tenant_id=:tenant AND keycloak_sub=:subject
    """), {"tenant": TENANT, "subject": HOST_SUBJECT})
    owner = "unbound" if org is None else "bound" if org == PRIMARY else "different_org"
    session.execute(text("SELECT set_config('app.current_tenant_id',:tid,true)"), {"tid": str(STARTUP_TENANT)})
    return {"marketplace": marketplace, "primary": "present" if primary else "absent",
            "owner": owner, "startup": tenant_state(session, STARTUP_TENANT)}


def snapshot(env, *, fleet=False):
    engine = create_engine(database(env), hide_parameters=True, connect_args={
        "options": "-c default_transaction_read_only=on -c statement_timeout=10000",
        "connect_timeout": 5,
    })
    try:
        with Session(engine) as session:
            # All reads must see the same repeatable-read transaction. The
            # outer Session owns rollback and closes before any evaluation.
            source = SqlPersistSession(lambda: nullcontext(session))
            rows = source.load_rows_snapshot(TABLES, TENANT)
            shapes = {}
            maintenance = {}
            if fleet and env.get("PLANE_TEST_MANAGED_LABS"):
                shapes = shape_inventory(session, rows["devices"])
                maintenance = maintenance_inventory(session, rows["devices"])
            reserved = source.reserved_lab_devices(TENANT)
            # Read before bindings switches the transaction to recipient tenants.
            benchmarks = {}
            if fleet and env.get("PLANE_TEST_MANAGED_LABS"):
                from hypermesh_service.benchmark_inventory import benchmark_inventory
                benchmarks = benchmark_inventory(session)
            states = bindings(session, fleet=fleet)
            if benchmarks and states["marketplace"] == "active":
                states["benchmarks"] = benchmarks
            if fleet:
                states["recipients"] = delegation_bindings(session, env)
                if shapes and states["marketplace"] == "active":
                    states["shapes"] = shapes
                if maintenance and states["marketplace"] == "active":
                    states["maintenance"] = maintenance
    finally:
        engine.dispose()
    return HypermeshStore(Inventory(rows, reserved)), states


def host_status(store, device, now):
    tunnel = store.tunnel_for_device(TENANT, device.id)
    return attach_host_health(store, device, device.to_host_status(tunnel), now=now)


def occupied(store, device, current=None):
    live = store.active_lease_on_device(TENANT, device.id)
    return (live and live.id != current) or device.id in store.reserved_lab_devices(TENANT)


def tunnel_ready(store, device, status, now):
    return peer_stage(store, device, status, now) == "ready"


def peer_stage(store, device, status, now):
    """Explain the existing tunnel gate without disclosing peer details."""
    tunnel = store.tunnel_for_device(TENANT, device.id)
    if not tunnel:
        return "tunnel_unallocated"
    if tunnel.revoked_at or status.tunnel_readiness == "tunnel_revoked":
        return "tunnel_revoked"
    if tunnel.expires_at and tunnel.expires_at <= now:
        return "expired"
    if not tunnel.assigned_gateway_id:
        return "gateway_unassigned"
    return status.tunnel_readiness or "unknown"


def host_state(store, device, now, *, current=None):
    if not device.enrolled:
        return "not_enrolled"
    if device.last_heartbeat_at is None:
        return "heartbeat_missing"
    status = host_status(store, device, now)
    if status.stale or device.last_heartbeat_at > now:
        return "stale"
    if not status.host_build or status.host_build.channel != "test":
        return "wrong_channel"
    if status.sell_state == SellState.PAUSED:
        return "paused"
    if status.certification_fresh is not True:
        return "uncertified"
    if occupied(store, device, current):
        return "occupied"
    if not tunnel_ready(store, device, status, now):
        return "tunnel_pending"
    return "candidate"


def assessment(store, matches, catalog, eligible, certified, now):
    if not matches:
        return "missing"
    if len(matches) != 1:
        return "ambiguous"
    device = matches[0]
    state = host_state(store, device, now)
    if state not in ("candidate", "tunnel_pending"):
        return state
    entry = store.catalog_for(TENANT).get(catalog)
    if entry is None:
        return "missing"
    if device.class_id != entry.class_id:
        return "class_mismatch"
    if catalog not in certified.get(device.id, ()):
        return "uncertified"
    if device.id not in eligible:
        return "ineligible"
    return state


def fleet_state(devices):
    hosts = [d for d in devices if d.role == PlaneRole.HOST]
    if not hosts:
        return "empty"
    active = [d for d in hosts if d.archived_at is None]
    if not active:
        return "archived_only"
    return "enrolled" if any(d.enrolled for d in active) else "unenrolled"


def lab_state(devices, alias, hardware):
    from hypermesh_service.scoped_enrollment import SHARED_SERIAL_PREFIX

    serial = SHARED_SERIAL_PREFIX + alias
    rows = [d for d in devices if d.serial == serial or (d.host_name or "").lower() == alias]
    active = [d for d in rows if d.archived_at is None]
    if not active:
        return "archived" if rows else "missing"
    if len(active) != 1:
        return "ambiguous"
    device = active[0]
    if (device.serial != serial or device.host_org_id != PRIMARY or device.class_id != hardware
            or device.role != PlaneRole.HOST or device.host_name not in (None, alias)):
        return "conflict"
    if not device.enrolled:
        return "grant_pending" if device.enroll_token_prefix else "grant_needed"
    if device.host_name != alias:
        return "conflict"
    if not device.last_heartbeat_at:
        return "heartbeat_missing"
    return "lab" if device.lab else "not_lab"


def maintenance_inventory(session, rows):
    from hypermesh_service.lab_controller import maintenance_blockers
    from hypermesh_service.managed_lab_fixture import CLASSES, aliases
    from hypermesh_service.persist import _device_from_row

    devices = [_device_from_row(row) for row in rows.values()]
    devices = [d for d in devices if d.tenant_id == TENANT and d.archived_at is None]
    results = {}
    for alias in aliases():
        if alias not in ("halo395-1", "halo495-1", "macmini-1"):
            continue
        hardware = CLASSES[alias]
        if lab_state(devices, alias, hardware) != "lab":
            continue
        device = next(d for d in devices if d.host_name == alias)
        results[hardware] = maintenance_blockers(session, device, alias) or ["no_local_blocker"]
    return results


def shape_inventory(session, rows):
    """Read only the registry status of each declared slot's current shape."""
    from hypermesh_service.managed_lab_fixture import CLASSES, aliases
    from hypermesh_service.persist import _device_from_row

    devices = [_device_from_row(row) for row in rows.values()]
    devices = [device for device in devices if device.tenant_id == TENANT and device.archived_at is None]
    results = {}
    for alias in aliases():
        hardware = CLASSES[alias]
        results[hardware] = "absent"
        if lab_state(devices, alias, hardware) not in {"lab", "not_lab", "heartbeat_missing"}:
            continue
        device = next(device for device in devices if device.host_name == alias)
        if not device.hardware_shape_signature:
            continue
        approved = session.scalar(text("""
            SELECT approved_at IS NOT NULL FROM hypermesh_certification_shapes
            WHERE tenant_id = :tenant AND signature = :signature
        """), {"tenant": TENANT, "signature": device.hardware_shape_signature})
        if approved is not None:
            results[hardware] = "approved" if approved else "observed"
    return results


def heartbeat_status(store, devices, alias, state, now):
    if state == "heartbeat_missing":
        return "missing"
    if state not in {"lab", "not_lab"}:
        return "unavailable"
    # lab_state has already checked the unique active tenant slot and alias.
    device = next(d for d in devices if d.archived_at is None and d.host_name == alias)
    seen = device.last_heartbeat_at
    if (seen if seen.tzinfo else seen.replace(tzinfo=UTC)) > now:
        return "future"
    return "stale" if device_is_heartbeat_stale(store, device, now=now) else "current"


BUILD_RECORDS = {
    "macmini-1": "mac-build",
    "halo395-1": "halo-build", "halo495-1": "halo-build",
    "agx64-1": "jetson-build", "j4012-1": "jetson-build",
}


def lab_build(store, devices, alias, now):
    device = next(d for d in devices if d.archived_at is None and d.host_name == alias)
    health = store.device_health_for(TENANT).get(device.id)
    if (health is None or health.tenant_id != TENANT or health.device_id != device.id
            or health.build_channel != "test" or not health.build_number
            or health.build_version != f"0.0.{health.build_number}"
            or not re.fullmatch("[0-9a-f]{40}", health.build_commit or "")):
        return None
    seen = health.received_at
    if not timedelta(0) <= now - (seen if seen.tzinfo else seen.replace(tzinfo=UTC)) <= timedelta(minutes=2):
        return None
    return f"{health.build_version} {health.build_commit} {device.path_b_state.value}"


# Free-form dispatch details must never appear in the shared TEST report.
LAB_FAILURES = {"unbenchable:" + code: code for code in (
    "runtime_identity_unavailable", "runtime_identity_mismatch", "unsupported_fleet_runner",
    "fleet_measurement_failed", "expired_fleet_assignment", "fleet_backend_mismatch",
    "backend_or_memory_unavailable", "model_missing", "model_identity_mismatch",
    "runtime_start_failed", "runtime_not_ready", "fleet_measurement_timeout",
    "environment_changed", "fleet_workload_failed", "fleet_verifier_rejected",
    "unverified_fleet_measurement", "fleet_scorecard_rejected", "runtime_oom",
    "runtime_device_unavailable", "runtime_driver_manifest_missing",
    "metal_staging_failed", "metal_collector_failed", "metal_report_invalid",
    "metal_workload_failed", "metal_lease_blocked", "metal_input_drift",
)}
LAB_FAILURES.update({
    "Fleet benchmark assignment timed out": "assignment_timeout",
    "Certification result outside assigned environment": "inputs_changed",
    "no-timed-benchmark-sample": "no_sample",
    "unbenchable:scorecard-rejected": "scorecard_rejected",
    "unbenchable:model-run-failed": "model_run_failed",
    **{f"unbenchable:runtime_exit_{n}": "runtime_exit" for n in range(256)},
})


def latest_automatic_job(store, device):
    """Report only an automatic assignment for the current environment and model revision."""
    if not device.observed_environment_hash or not device.hardware_shape_signature:
        return None
    catalog = store.catalog_for(TENANT)
    latest = None
    for job in store.jobs_for(TENANT).values():
        binding = job.lab_binding or {}
        if (job.device_id != device.id or job.environment_hash != device.observed_environment_hash
                or binding.get("automatic") is not True or not binding.get("fleet_plan_id")
                or binding.get("hardware_shape_signature") != device.hardware_shape_signature):
            continue
        entry = catalog.get(job.catalog_id)
        if (entry and entry.benchmark_revision and str(entry.benchmark_revision) == binding.get("model_revision")
                and (latest is None or job.created_at > latest.created_at)):
            latest = job
    return latest


def fleet_scorecard(store, device, job):
    """Read the persisted publication, independent of native certification."""
    from hypermesh_service.benchmark_matrix import qualifies

    if job is None:
        return "unknown"
    if job.status.value == "failed":
        return "rejected" if job.dispatch_skip_reason in {
            "unbenchable:scorecard-rejected", "unbenchable:fleet_scorecard_rejected",
            "unbenchable:unverified_fleet_measurement",
        } else "unknown"
    if job.status.value != "passed":
        return "unknown"
    card = next((row for row in store.scorecards_for(TENANT).values()
                 if row.device_id == device.id and row.catalog_id == job.catalog_id), None)
    if card is None:
        return "missing"
    entry = store.catalog_for(TENANT)[job.catalog_id]
    if (card.certification_job_id != job.id or card.environment_hash != job.environment_hash
            or card.class_id != device.class_id or card.image_hash != job.file_hash
            or card.runtime != job.runtime or card.image_ref != job.image_ref
            or card.prompt_pack != job.suite_id or entry.file_hash != job.file_hash
            or entry.runtime != job.runtime or entry.image_ref != job.image_ref
            or entry.class_id != device.class_id):
        return "stale"
    sample = job.certification_evidence or {}
    try:
        if (card.sustained and job.image_hash == job.file_hash and qualifies(job, sample)
                and card.sample_ms == sample["sample_ms"]
                and card.decode_tok_s == sample["decode_tok_s"]
                and card.recorded_at == datetime.fromisoformat(sample["measured_at"])):
            return "accepted"
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    return "unknown"


def lab_report(store, devices, declared, *, now):
    from hypermesh_service.managed_lab_fixture import CLASSES

    for alias, hardware in CLASSES.items():
        state = lab_state(devices, alias, hardware) if alias in declared else "undeclared"
        yield f"TEST lab {hardware} {state}"
        heartbeat = heartbeat_status(store, devices, alias, state, now)
        yield f"TEST heartbeat {hardware} {heartbeat}"
        kind = BUILD_RECORDS.get(alias)
        if kind and state == "lab" and heartbeat == "current":
            build = lab_build(store, devices, alias, now)
            if build:
                yield f"TEST {kind} {hardware} {build}"
                device = next(d for d in devices if d.archived_at is None and d.host_name == alias)
                status = host_status(store, device, now)
                fresh = "current" if status.certification_fresh else "uncertified"
                hold = "held" if device.selling_held else "clear"
                job = latest_automatic_job(store, device)
                outcome = job.status.value if job else "unobserved"
                yield (f"TEST lab-status {hardware} {fresh} {status.sell_state.value} "
                       f"{hold} {outcome}")
                assigned = job.created_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if job else "unknown"
                yield f"TEST fleet-card {hardware} {fleet_scorecard(store, device, job)} {assigned}"
                if outcome == "failed":
                    category = LAB_FAILURES.get(job.dispatch_skip_reason, "other")
                    yield f"TEST lab-failure {hardware} {category}"
    for catalog in CATALOGS:
        entry = store.catalog_for(TENANT).get(catalog)
        state = "registered" if entry and entry.benchmark_revision else "no_revision"
        yield f"TEST lab {catalog} {state}"


def reference_stage(store, device, catalog):
    """Only the assignment tells us whether Plane found a matching reference."""
    from hypermesh_service.domain.models import JobKind, JobStatus
    from hypermesh_service.lab_reports import SUSTAINED_PROTOCOLS

    jobs = (job for job in store.jobs_for(TENANT).values()
            if job.device_id == device.id and job.catalog_id == catalog
            and job.environment_hash == device.observed_environment_hash
            and job.suite_id in SUSTAINED_PROTOCOLS)
    latest = max(jobs, key=lambda job: job.created_at, default=None)
    if latest is None:
        return "unobserved"
    if latest.kind == JobKind.COMPACT_CERT:
        return "reference_bound"
    if latest.kind == JobKind.PATH_B:
        if latest.status == JobStatus.PENDING:
            return "first_pending"
        return "first_passed" if latest.status == JobStatus.PASSED else "first_failed"
    return "unobserved"


# Never forward arbitrary lease diagnostics (some include byte counts or IDs).
RENTER_REASONS = frozenset({
    "private_lab_reserved", "reboot_required", "selling_hold", "not_selling",
    "owner_closure_draining", "not_model_host", "heartbeat_stale", "host_update_overdue",
    "compact_cert_pending", "live_lease", "certification_not_green", "catalog_size_missing",
    "hardware_class_missing", "class_memory_insufficient", "model_cache_quota_insufficient",
})


def renter_reason(reason):
    if reason in RENTER_REASONS:
        return reason
    if reason and reason.startswith("lab_pull skipped: host disk free space "):
        return "disk_insufficient"
    if reason == "lab_pull skipped: health.disk_free_bytes is absent":
        return "disk_unknown"
    return "other_exclusion"


def placement_details(store, devices, declared, eligible, certified, exclusions, now):
    from hypermesh_service.managed_lab_fixture import CLASSES

    for alias, hardware in CLASSES.items():
        if alias not in declared:
            continue
        for scope in SCOPES.values():
            if scope.hardware != hardware:
                continue
            catalog = scope.catalog
            prefix = f"TEST placement {hardware} {catalog}"
            state = lab_state(devices, alias, hardware)
            if state != "lab":
                yield f"{prefix} {state}"
                continue
            device = next(d for d in devices if d.archived_at is None and d.host_name == alias)
            result = assessment(store, [device], catalog, eligible[catalog], certified, now)
            if catalog_state(store.catalog_for(TENANT).get(catalog), hardware) != "certified":
                result = "catalog_unavailable"
            reason = exclusions[catalog].get(str(device.id))
            renter = "eligible" if device.id in eligible[catalog] else renter_reason(reason)
            status = host_status(store, device, now)
            fields = (
                result, "current" if status.certification_fresh else "uncertified",
                reference_stage(store, device, catalog), status.sell_state.value,
                "held" if device.selling_held else "clear",
                "paired" if catalog in certified.get(device.id, ()) else "unpaired",
                "occupied" if occupied(store, device) else "idle",
                "ready" if tunnel_ready(store, device, status, now) else "pending", renter,
            )
            yield prefix + " " + " ".join(fields)
            live = store.active_lease_on_device(TENANT, device.id)
            phase = live.status.value if live else "none"
            yield f"TEST peer {hardware} {peer_stage(store, device, status, now)} {phase}"


def registration(named, matches):
    if not matches:
        return ("archived" if named else "absent"), "unknown"
    if len(matches) != 1:
        return "ambiguous", "unknown"
    device = matches[0]
    state = "enrolled" if device.enrolled else "unenrolled"
    return (state if device.role == PlaneRole.HOST else "other_role",
            "primary" if device.host_org_id == PRIMARY else "other")


def catalog_state(entry, expected_class):
    if entry is None:
        return "absent"
    if entry.class_id != expected_class:
        return "wrong_class"
    return "certified" if entry.certified else "uncertified"


def delegated_candidates(store, scope, recipients, eligible, certified, now, devices=None, *, require_tunnel=False):
    """Read-only marketplace placement for one fixed TEST beneficiary."""
    if scope not in SCOPES.values() or scope not in recipients or MARKETPLACE_TENANT_ID != TENANT:
        return
    entry = store.catalog_for(TENANT).get(scope.catalog)
    if catalog_state(entry, scope.hardware) != "certified" or entry.tenant_id != TENANT:
        return
    if devices is None:
        devices = store.devices_for(TENANT)
    for device in devices.values():
        if (device.tenant_id != TENANT or device.host_org_id != PRIMARY
                or device.role != PlaneRole.HOST or device.archived_at is not None):
            continue
        state = assessment(store, [device], scope.catalog, eligible, certified, now)
        if state == "candidate" or (state == "tunnel_pending" and not require_tunnel):
            yield device.id


def delegation_report(store, marketplace, recipients, eligible, certified, now):
    for name, scope in SCOPES.items():
        if marketplace != "active" or scope not in recipients:
            status = "unbound"
        elif any(delegated_candidates(store, scope, recipients, eligible[scope.catalog], certified, now,
                                      require_tunnel=True)):
            status = "candidate"
        else:
            status = "unavailable"
        yield f"TEST delegation {name} {status}"


def report(store, bindings, *, fleet=False):
    now = datetime.now(UTC)
    exclusions = {catalog: {} for catalog in CATALOGS}
    eligible = {
        catalog: {device.id for device in list_renter_host_devices(
            store, TENANT, catalog, exclusion_report=exclusions[catalog])}
        for catalog in CATALOGS
    }
    certified = certified_catalog_ids_by_device(store, TENANT)
    devices = [d for d in store.devices_for(TENANT).values() if d.tenant_id == TENANT]
    states = dict(bindings, fleet=fleet_state(devices))
    for catalog, hardware in zip(CATALOGS, (HardwareClassId.AGX_LARGE, HardwareClassId.NX_VOLUME), strict=True):
        states["catalog/" + catalog] = catalog_state(store.catalog_for(TENANT).get(catalog), hardware)
    lines = []
    for hardware, result in states.pop("benchmarks", {}).items():
        lines.append(f"TEST benchmark {hardware} {result}")
    recipients = states.pop("recipients", None)
    if fleet and recipients is not None:
        lines.extend(delegation_report(store, states["marketplace"], recipients, eligible, certified, now))
    shapes = states.pop("shapes", {})
    maintenance = states.pop("maintenance", {})
    if fleet:
        if os.environ.get("PLANE_TEST_MANAGED_LABS") and states["marketplace"] == "active":
            from hypermesh_service.managed_lab_fixture import aliases
            declared = aliases()
            lines.extend(lab_report(store, devices, declared, now=now))
            for hardware, reasons in maintenance.items():
                lines.extend(f"TEST maintenance {hardware} {reason}" for reason in reasons)
            lines.extend(placement_details(store, devices, declared, eligible, certified, exclusions, now))
            lines.extend(f"TEST shape {hardware} {status}" for hardware, status in shapes.items())
        hosts = [d for d in devices if d.role == PlaneRole.HOST and d.archived_at is None]
        for catalog in CATALOGS:
            result = "unavailable"
            if states["marketplace"] == "active" and states["catalog/" + catalog] == "certified":
                for device in hosts:
                    reason = assessment(store, [device], catalog, eligible[catalog], certified, now)
                    if reason == "candidate":
                        result = reason
                        break
                    if reason == "tunnel_pending":
                        result = reason
            lines.append(f"TEST capacity fleet {catalog} {result}")
    else:
        lines.extend(named_report(store, devices, states, eligible, certified, now))
    lines.extend(f"TEST inventory {key} {value}" for key, value in states.items())
    return "\n".join(lines)


def named_report(store, devices, states, eligible, certified, now):
    """Compatibility for the original Infra client during rollout."""
    for host in HOSTS:
        named = [d for d in devices if (d.host_name or "").lower() == host.lower()]
        matches = [d for d in named if d.archived_at is None]
        states["host/" + host], states["org/" + host] = registration(named, matches)
        for catalog in CATALOGS:
            reason = assessment(store, matches, catalog, eligible[catalog], certified, now)
            if reason == "candidate" and states["marketplace"] != "active":
                reason = "ineligible"
            yield f"TEST capacity {host} {catalog} {reason}"


def unique(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate fields")
    return values


def main():
    # Native placement diagnostics contain device IDs. Only bounded
    # classifications may leave this single-process command.
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        raw = sys.stdin.buffer.read(1025)
        if len(raw) > 1024:
            raise ValueError("Unexpected inventory")
        query = json.loads(raw.decode("ascii"), object_pairs_hook=unique)
        catalogs = {"catalogs": list(CATALOGS)}
        if query == catalogs:
            result = report(*snapshot(os.environ, fleet=True), fleet=True)
        elif query == dict(catalogs, hosts=list(HOSTS)):
            result = report(*snapshot(os.environ))
        else:
            raise ValueError("Unexpected inventory")
    except Exception:
        raise SystemExit("TEST capacity unavailable") from None
    finally:
        logging.disable(previous)
    print(result)


if __name__ == "__main__":
    main()
