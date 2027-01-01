"""Single-operation TEST lab controller requests. No browser or fleet session."""
import base64
import os
import time
from typing import Literal
from uuid import UUID

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, mldsa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_der_public_key
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text

from hypermesh_service.domain.models import hash_enroll_token, new_enroll_token, token_prefix
from hypermesh_service.experimental_classes import require_experimental_admission
from hypermesh_service.managed_lab_fixture import CLASSES, PRIMARY, SHARED_SERIAL_PREFIX, TENANT, aliases
from hypermesh_service.models import HypermeshDevice
from hypermesh_service.persist import OWNER_TENANT_SQL
from hypermesh_service.startup_lease import database

TERMS = "hypermesh-terms-inline-2026-11-05-r1"


class LabRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    alias: str = Field(pattern=r"^[a-z0-9-]{1,63}$")
    issued: int = Field(strict=True, gt=0)
    device_id: UUID | None = None
    signature: str = Field(max_length=6172)  # Base64 of a 4627-byte ML-DSA-87 signature

    def message(self):
        action = f"grant/{self.device_id}" if self.device_id else "observe"
        return f"plane-lab-v1/{TENANT}/{PRIMARY}/{self.alias}/{action}/{self.issued}".encode()


def authorize(body, tenant, now):
    key = os.getenv("PLANE_TEST_LAB_CONTROLLER_SPKI")
    if not key or str(tenant) != TENANT or body.alias not in aliases():
        raise HTTPException(403, "Unavailable TEST controller")
    try:
        public = load_der_public_key(base64.b64decode(key, validate=True))
        if not 0 <= now - body.issued < 60:
            raise ValueError
        signature = base64.b64decode(body.signature, validate=True)
        if isinstance(public, (Ed25519PublicKey, mldsa.MLDSA44PublicKey,
                               mldsa.MLDSA65PublicKey, mldsa.MLDSA87PublicKey)):
            public.verify(signature, body.message())
        elif isinstance(public, ec.EllipticCurvePublicKey) and public.key_size >= 384:
            public.verify(signature, body.message(), ec.ECDSA(hashes.SHA384()))
        else:
            raise ValueError
    except (ValueError, InvalidSignature, UnsupportedAlgorithm):
        raise HTTPException(401, "Invalid TEST controller request") from None


def _test_slot_query(body):
    query = select(HypermeshDevice).where(
        HypermeshDevice.tenant_id == UUID(TENANT), HypermeshDevice.host_org_id == UUID(PRIMARY),
        HypermeshDevice.serial == SHARED_SERIAL_PREFIX + body.alias,
        HypermeshDevice.class_id == CLASSES[body.alias], HypermeshDevice.role == "host",
        HypermeshDevice.host_type == "model")
    if isinstance(body, MaintenanceRequest) and body.action == "release":
        return query.where(HypermeshDevice.id == body.device_id)
    return query.where(
        HypermeshDevice.archived_at.is_(None),
        HypermeshDevice.owner_close_requested_at.is_(None))


def load_test_slot(session, body):
    query = _test_slot_query(body)
    row = session.scalar(query.with_for_update() if body.device_id else query)
    if row is None or row.host_name not in (None, "", body.alias):
        raise HTTPException(404, "Missing TEST slot")
    return row


def prepare_terms(session, names):
    if os.getenv("PLANE_TEST_LAB_TERMS") != TERMS:
        return
    for alias in names:
        session.execute(text("""
            UPDATE hypermesh_devices SET lab_fixture_terms=jsonb_build_object(
                'version', CAST(:version AS text), 'synthetic', true, 'created_at', now())
            WHERE tenant_id=:tenant AND host_org_id=:org AND serial=:serial
              AND role='host' AND class_id=:class_id AND archived_at IS NULL
              AND lab_fixture_terms IS NULL AND NOT enrolled
        """), dict(version=TERMS, tenant=UUID(TENANT), org=UUID(PRIMARY),
                   serial=SHARED_SERIAL_PREFIX + alias, class_id=CLASSES[alias]))


def handle(persist, body, capacity=None):
    if database(os.environ) != persist.engine.url:
        raise HTTPException(403, "TEST database required")
    with persist.session_factory() as session, session.begin():
        session.execute(text(OWNER_TENANT_SQL), {"tid": TENANT})
        from hypermesh_service.startup_capacity import HOST_SUBJECT
        if session.scalar(text("""
            SELECT organization_id FROM host_organization_bindings
            WHERE tenant_id=:tenant AND keycloak_sub=:subject
        """), dict(tenant=UUID(TENANT), subject=HOST_SUBJECT)) != UUID(PRIMARY):
            raise HTTPException(403, "TEST owner binding required")
        row = load_test_slot(session, body)
        if isinstance(body, MaintenanceRequest):
            status, drained = reserve_maintenance(session, row, body, capacity)
            return dict(alias=body.alias, device_id=row.id, operation=body.operation, status=status, drained=drained)
        if body.device_id:
            return grant(session, row, body)
        return dict(id=row.id, host_name=row.host_name, enrolled=row.enrolled,
                    lab=row.lab, last_heartbeat_at=row.last_heartbeat_at)


def grant(session, row, body):
    if row.id != body.device_id or row.enrolled or not 0 <= time.time() - body.issued < 60:
        raise HTTPException(409, "Expected current pending TEST slot")
    require_experimental_admission(row.class_id)
    token = new_enroll_token()
    token_hash = hash_enroll_token(token)
    updated = session.scalar(text("""
        UPDATE hypermesh_devices SET lab_controller_last_issue=:issued, lab_controller_grant=:digest
        WHERE id=:device AND tenant_id=:tenant AND host_org_id=:org
          AND lab_fixture_terms->>'version'=:version AND lab_fixture_terms->>'synthetic'='true'
          AND (lab_controller_last_issue IS NULL OR lab_controller_last_issue < :issued)
        RETURNING id
    """), dict(device=row.id, tenant=UUID(TENANT), org=UUID(PRIMARY), issued=body.issued, version=TERMS, digest=token_hash))
    if updated != row.id or os.getenv("PLANE_TEST_LAB_TERMS") != TERMS:
        raise HTTPException(409, "Repeated grant or missing TEST fixture")
    row.enroll_token_hash = token_hash
    row.enroll_token_prefix = token_prefix(token)
    return dict(enroll_token=token, synthetic_terms_version=TERMS)


def verify_fixture(session, row, body, presented):
    """Only an owner-issued TEST grant can select the synthetic account path."""
    issued = session.scalar(text("""
        SELECT lab_controller_last_issue FROM hypermesh_devices
        WHERE tenant_id=:tenant AND host_org_id=:org AND id=:device
          AND lab_controller_grant=:digest
    """), dict(tenant=UUID(TENANT), org=UUID(PRIMARY), device=row.id, digest=presented))
    if issued is None and body.synthetic_terms_version is None:
        return
    if not row.serial.startswith(SHARED_SERIAL_PREFIX) or body.host_name not in aliases():
        raise HTTPException(403, "Declared TEST lab required")
    if (body.synthetic_terms_version != TERMS or issued is None
            or not os.getenv("PLANE_TEST_LAB_CONTROLLER_SPKI")
            or os.getenv("PLANE_TEST_LAB_TERMS") != TERMS
            or (not row.enrolled and not 0 <= time.time() - issued < 300)):
        raise HTTPException(403, "Current synthetic TEST enrollment required")


async def check_authority(tenant, device, *, session=None, maintenance_release=False):
    from api.domain.operator.bans import ban_book
    from hypermesh_service.device_access import session_host_org
    from hypermesh_service.host_setup_operator import EMAIL
    from hypermesh_service.identity_authority import subject_banned
    from hypermesh_service.startup_capacity import HOST_SUBJECT

    if (str(tenant) != TENANT or not os.getenv("PLANE_TEST_LAB_CONTROLLER_SPKI")
            or not aliases()):
        raise HTTPException(403, "Declared TEST controller required")
    owner = UUID(HOST_SUBJECT)
    if ban_book().active_row(tenant, "user", owner) is not None:
        raise HTTPException(403, "TEST owner unavailable")
    # The declared actor is fixed, never selected by the caller. Registration
    # checks active membership, subject and Host group through staged User.
    claims = {"sub": HOST_SUBJECT, "email": EMAIL}
    if session is None:
        org = await session_host_org(tenant, claims)
    else:
        from hypermesh_service.host_registration import owner as registered_owner

        org = await registered_owner(session, tenant, claims)
    if str(org) != PRIMARY:
        raise HTTPException(403, "Expected primary TEST organization")
    # A signed maintenance release must clear capacity even when the device
    # was later banned or retired; the signature binds tenant, device, and op.
    if device is not None and not maintenance_release:
        if (ban_book().active_row(tenant, "device", device) is not None
                or await subject_banned(None, tenant, users=(owner,), devices=(device,),
                                        registration_org=org)):
            raise HTTPException(403, "TEST device unavailable")


class MaintenanceRequest(LabRequest):
    alias: Literal["halo395-1", "halo495-1", "macmini-1", "agx64-1", "j4012-1"]
    device_id: UUID
    operation: UUID
    action: Literal["acquire", "first-start", "recover-287", "reserve-reboot", "release"]

    def message(self):
        return (f"plane-lab-maintenance-v1/{TENANT}/{PRIMARY}/{self.alias}/"
                f"{self.device_id}/{self.operation}/{self.action}/{self.issued}").encode()


def maintenance_blockers(session, row, alias, *, first_start=False):
    """Local reasons only. The shared slot still requires an atomic reservation."""
    from hypermesh_service.models import HypermeshJob, HypermeshLease
    from hypermesh_service.domain.models import LeaseStatus

    reasons = []
    eligible = (row.last_heartbeat_at is None if first_start else
                row.lab and alias in ("halo395-1", "halo495-1", "macmini-1"))
    if not row.enrolled or not eligible or row.host_name != alias:
        reasons.append("registration")
    if row.sell_state not in ("selling", "n/a"):
        reasons.append("sell_state")
    if row.leaser_selling_hold or row.admin_selling_hold:
        reasons.append("selling_hold")
    if row.reboot_required:
        reasons.append("reboot_required")
    if row.path_b_state == "suspended":
        reasons.append("suspended")
    for model, busy, reason in (
        (HypermeshLease, HypermeshLease.status.notin_(
            (LeaseStatus.ENDED, LeaseStatus.FAILED, LeaseStatus.REFUNDED)), "live_lease"),
        (HypermeshJob, HypermeshJob.status == "pending", "pending_job"),
    ):
        if session.scalar(select(model.id).where(
                model.tenant_id == row.tenant_id, model.device_id == row.id, busy).limit(1)):
            reasons.append(reason)
    return reasons


def idle_test_health(session, row):
    from datetime import UTC, datetime, timedelta
    from hypermesh_service.models import HypermeshDeviceHealth

    health = session.scalar(select(HypermeshDeviceHealth).where(
        HypermeshDeviceHealth.tenant_id == row.tenant_id, HypermeshDeviceHealth.device_id == row.id))
    if (health is not None and health.build_channel == "test" and health.lease_container_count == 0
            and timedelta(0) <= datetime.now(UTC) - health.received_at <= timedelta(minutes=2)):
        return health
    return None


def legacy_halo_update(session, row, alias, blockers):
    """Only the signed updater may reserve a reboot-held, idle legacy TEST Halo."""
    if alias not in ("halo395-1", "halo495-1") or any(b != "reboot_required" for b in blockers):
        return False
    health = idle_test_health(session, row)
    return health is not None and health.build_number == 287 and health.build_version == "0.0.287"


def maintenance_eligible(session, row, body, blockers):
    if body.action == "reserve-reboot":
        # The owner verifies the OS marker and local idle state separately.
        return (body.alias == "halo395-1" and row.sell_state == "draining"
                and set(blockers) == {"sell_state", "reboot_required"}
                and idle_test_health(session, row) is not None)
    if body.action == "recover-287":
        return legacy_halo_update(session, row, body.alias, blockers)
    return not blockers


def reserve_maintenance(session, row, body, capacity):
    if row.id != body.device_id or not body.operation.int or not 0 <= time.time() - body.issued < 60:
        raise HTTPException(409, "Expected current TEST device and operation")
    if capacity is None or (row.tenant_id, row.id) not in capacity.devices:
        raise HTTPException(503, "TEST shared capacity unavailable")
    action = "release"
    if body.action != "release":
        blockers = maintenance_blockers(session, row, body.alias, first_start=body.action == "first-start")
        eligible = maintenance_eligible(session, row, body, blockers)
        # Busy still resolves a lost acquire reply for this exact operation.
        action = "acquire" if eligible else "busy"
    status = capacity.maintenance(row.tenant_id, row.id, body.operation, action)
    if status not in (("held", "occupied") if body.action != "release" else ("released",)):
        raise HTTPException(409, "Incompatible TEST maintenance operation")
    return status, status == "held" and action == "acquire"
