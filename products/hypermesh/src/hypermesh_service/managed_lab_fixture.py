"""Declared TEST host slots. Only scoped enrollment can turn one into a host."""
import json
import os
from datetime import UTC, datetime
from uuid import UUID, uuid4, uuid5

from sqlalchemy import func, or_, select, text
from sqlalchemy.dialects.postgresql import insert

from hypermesh_service.marketplace_fixture import TENANT, PRIMARY
from hypermesh_service.models import HypermeshDevice as Device
from hypermesh_service.persist import OWNER_TENANT_SQL
from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID
from hypermesh_service.scoped_enrollment import SHARED_SERIAL_PREFIX, require_managed_scope
from hypermesh_service.startup_lease import database
from hypermesh_service.strix_vulkan import HALO_CLASSES

CLASSES = {"agx64-1": "agx-large", "j4012-1": "nx-volume", "macmini-1": "apple-silicon", **HALO_CLASSES}
ACTOR = "plane:test-managed-lab:v1"


def aliases():
    raw = os.getenv("PLANE_TEST_MANAGED_LABS")
    if not raw or os.getenv("HYPERMESH_DEPLOYMENT_TIER") != "test":
        return ()
    if (os.getenv("PLANE_TEST_MARKETPLACE_FIXTURE") != TENANT + "," + PRIMARY
            or str(MARKETPLACE_TENANT_ID) != TENANT
            or os.getenv("HYPERMESH_NETWORK_ID", "hyperme.sh") != "hyperme.sh"):
        raise ValueError("Invalid TEST lab scope")
    names = json.loads(raw)
    if (not isinstance(names, list) or any(not isinstance(a, str) or a not in CLASSES for a in names)
            or len(names) != len(set(names))):
        raise ValueError("Invalid TEST lab declarations")
    for alias in names:
        require_managed_scope(UUID(TENANT), UUID(PRIMARY), SHARED_SERIAL_PREFIX + alias, CLASSES[alias])
    return names


def provision(store, persist):
    names = aliases()
    if not names:
        return
    if database(os.environ) != persist.engine.url:
        raise ValueError("TEST lab fixture requires the TEST Compose database")
    with persist.session_factory() as session, session.begin():
        session.execute(text(OWNER_TENANT_SQL), {"tid": TENANT})
        prepare_slots(session, store.classes_for(MARKETPLACE_TENANT_ID), names)
        from hypermesh_service.lab_controller import prepare_terms
        prepare_terms(session, names)


def prepare_slots(session, classes, names):
    for alias in names:
        serial = SHARED_SERIAL_PREFIX + alias
        # Never recreate an archived row, displace a browser profile or rotate
        # a pending grant. The partial unique serial index handles concurrent starts.
        if session.scalar(select(Device.id).where(
                Device.tenant_id == UUID(TENANT),
                or_(Device.serial == serial, func.lower(Device.host_name) == alias)).limit(1)):
            continue
        hardware = classes[CLASSES[alias]]
        session.execute(insert(Device).values(
            id=uuid4(), tenant_id=UUID(TENANT), host_org_id=UUID(PRIMARY), serial=serial,
            class_id=hardware.id, created_at=datetime.now(UTC), role="host", host_type="model",
            path_a=dict(sku=hardware.sku, vendor=hardware.vendor, module=hardware.module,
                        identity=serial, intake_result="pending"),
            enrolled=False, lab=False, sell_state="n/a", loaded_instance_state="none",
            path_b_state="uncertified",
        ).on_conflict_do_nothing())


def matches(device):
    if not os.getenv("PLANE_TEST_MANAGED_LABS") or not device.serial.startswith(SHARED_SERIAL_PREFIX):
        return False
    alias = device.serial.removeprefix(SHARED_SERIAL_PREFIX)
    return (alias in aliases() and device.tenant_id == UUID(TENANT) and device.host_org_id == UUID(PRIMARY)
            and device.class_id == CLASSES[alias] and device.host_name == alias
            and device.enrolled and device.archived_at is None)


def request_id(device):
    return uuid5(device.id, ACTOR)


def save_published_scorecard(session, job):
    """Persist the pair in the verified catalog update transaction, never on sample receipt."""
    from hypermesh_service.models import HypermeshScorecard as Card

    device = session.scalar(select(Device).where(
        Device.tenant_id == job.tenant_id, Device.id == job.device_id,
        Device.role == "host", Device.host_type == "model", Device.lab.is_(True),
        Device.observed_environment_hash == job.environment_hash,
        Device.hardware_shape_signature == job.lab_binding["hardware_shape_signature"],
    ))
    if not device or not matches(device):
        return
    evidence = job.certification_evidence
    values = dict(
        class_id=device.class_id, serial=device.serial, environment_hash=job.environment_hash,
        certification_job_id=job.id, image_hash=job.file_hash, runtime=job.runtime,
        prompt_pack=job.suite_id, image_ref=job.image_ref, sample_ms=evidence["sample_ms"],
        decode_tok_s=evidence["decode_tok_s"], sustained=evidence["sustained"],
        thermal_c=evidence.get("thermal_c"), recorded_at=datetime.fromisoformat(evidence["measured_at"]),
        host_version=None, source_repo=None, source_commit=None, source_path=None, content_sha256=None,
    )
    statement = insert(Card).values(
        id=job.id, tenant_id=job.tenant_id, device_id=job.device_id, catalog_id=job.catalog_id, **values)
    session.execute(statement.on_conflict_do_update(
        constraint="uq_hm_scorecard_device_catalog", set_=values,
        where=Card.recorded_at < statement.excluded.recorded_at))
