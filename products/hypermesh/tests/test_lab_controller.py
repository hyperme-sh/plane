import base64
import time
from types import SimpleNamespace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID, uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import HTTPException

from hypermesh_service import lab_controller as lab


@pytest.fixture
def signed(monkeypatch):
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    monkeypatch.setenv("PLANE_TEST_LAB_CONTROLLER_SPKI", base64.b64encode(public).decode())
    monkeypatch.setattr(lab, "aliases", lambda: ["agx64-1", "j4012-1"])
    body = lab.LabRequest(alias="agx64-1", issued=int(time.time()), device_id=uuid4(), signature="")
    body.signature = base64.b64encode(key.sign(body.message())).decode()
    return body


def test_request_is_bound_to_operation_slot_and_time(signed):
    tenant = UUID(lab.TENANT)
    lab.authorize(signed, tenant, signed.issued + 59)
    for modified in (dict(alias="j4012-1"), dict(device_id=None), dict(device_id=uuid4()),
                     dict(signature="bad"), dict(issued=signed.issued-1)):
        with pytest.raises(HTTPException):
            lab.authorize(signed.model_copy(update=modified), tenant, signed.issued)
    for when in (signed.issued - 1, signed.issued + 60):
        with pytest.raises(HTTPException):
            lab.authorize(signed, tenant, when)
    with pytest.raises(HTTPException):
        lab.authorize(signed, uuid4(), signed.issued)


def test_disabled_without_test_declaration(monkeypatch):
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "production")
    monkeypatch.delenv("PLANE_TEST_MANAGED_LABS", raising=False)
    monkeypatch.setenv("PLANE_TEST_LAB_CONTROLLER_SPKI", "unused")
    with pytest.raises(HTTPException):
        lab.authorize(SimpleNamespace(alias="agx64-1"), UUID(lab.TENANT), 0)


def test_pending_slot_only(signed, monkeypatch):
    monkeypatch.setenv("PLANE_TEST_LAB_TERMS", lab.TERMS)
    session = Mock()
    row = SimpleNamespace(id=signed.device_id, enrolled=False, class_id="agx-large")
    session.scalar.side_effect = [row.id, None]
    result = lab.grant(session, row, signed)
    assert result["synthetic_terms_version"] == lab.TERMS
    assert lab.hash_enroll_token(result["enroll_token"]) == row.enroll_token_hash
    with pytest.raises(HTTPException):
        lab.grant(session, row, signed)
    row.enrolled = True
    with pytest.raises(HTTPException):
        lab.grant(session, row, signed)
    assert session.scalar.call_count == 2


def test_fixture_requires_matching_fresh_grant(monkeypatch, signed):
    session = Mock()
    row = SimpleNamespace(id=signed.device_id, serial=lab.SHARED_SERIAL_PREFIX + signed.alias, enrolled=False)
    body = SimpleNamespace(host_name=signed.alias, synthetic_terms_version=lab.TERMS)
    monkeypatch.setenv("PLANE_TEST_LAB_TERMS", lab.TERMS)
    session.scalar.return_value = signed.issued
    lab.verify_fixture(session, row, body, "digest")
    for issued in (None, signed.issued - 301):
        session.scalar.return_value = issued
        with pytest.raises(HTTPException):
            lab.verify_fixture(session, row, body, "digest")
    session.scalar.return_value = signed.issued
    body.synthetic_terms_version = None
    with pytest.raises(HTTPException):
        lab.verify_fixture(session, row, body, "digest")


def test_unrelated_shared_token_does_not_require_lab_declaration(monkeypatch):
    session = Mock()
    session.scalar.return_value = None
    monkeypatch.setattr(lab, "aliases", Mock(side_effect=AssertionError))
    lab.verify_fixture(session, SimpleNamespace(id=uuid4()), SimpleNamespace(synthetic_terms_version=None), "other")


def test_controller_key_rotation(monkeypatch, signed):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP384R1())
    public = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    monkeypatch.setenv("PLANE_TEST_LAB_CONTROLLER_SPKI", base64.b64encode(public).decode())
    with pytest.raises(HTTPException):
        lab.authorize(signed, UUID(lab.TENANT), signed.issued)
    signature = key.sign(signed.message(), ec.ECDSA(hashes.SHA384()))
    signed.signature = base64.b64encode(signature).decode()
    lab.authorize(signed, UUID(lab.TENANT), signed.issued)


def test_controller_grant_refused_after_key_removal(monkeypatch, signed):
    monkeypatch.delenv("PLANE_TEST_LAB_CONTROLLER_SPKI")
    monkeypatch.setenv("PLANE_TEST_LAB_TERMS", lab.TERMS)
    session = Mock()
    session.scalar.return_value = signed.issued
    row = SimpleNamespace(id=signed.device_id, serial=lab.SHARED_SERIAL_PREFIX + signed.alias, enrolled=False)
    for version in (None, lab.TERMS):
        body = SimpleNamespace(host_name=signed.alias, synthetic_terms_version=version)
        with pytest.raises(HTTPException):
            lab.verify_fixture(session, row, body, "digest")


def test_maintenance_signature_cannot_be_reused_for_release_or_enrollment(monkeypatch):
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
    monkeypatch.setenv("PLANE_TEST_LAB_CONTROLLER_SPKI", base64.b64encode(public).decode())
    monkeypatch.setattr(lab, "aliases", lambda: ["macmini-1", "halo395-1"])
    body = lab.MaintenanceRequest(alias="macmini-1", issued=int(time.time()), signature="",
                                  device_id=uuid4(), operation=uuid4(), action="acquire")
    body.signature = base64.b64encode(key.sign(body.message())).decode()
    tenant = UUID(lab.TENANT)
    lab.authorize(body, tenant, body.issued)
    for update in (dict(action="release"), dict(operation=uuid4()), dict(alias="halo395-1"), dict(device_id=uuid4())):
        with pytest.raises(HTTPException):
            lab.authorize(body.model_copy(update=update), tenant, body.issued)
    with pytest.raises(HTTPException):
        lab.authorize(lab.LabRequest(**body.model_dump(exclude={"operation", "action"})), tenant, body.issued)


def test_owner_holds_and_active_work_exclude_maintenance():
    row = SimpleNamespace(id=uuid4(), tenant_id=UUID(lab.TENANT), host_name="halo495-1", enrolled=True,
                          lab=True, leaser_selling_hold=False, admin_selling_hold=False, reboot_required=False,
                          path_b_state="uncertified", sell_state="paused")
    body = lab.MaintenanceRequest(alias=row.host_name, issued=int(time.time()), signature="",
                                  device_id=row.id, operation=uuid4(), action="acquire")
    capacity = Mock(devices={(row.tenant_id, row.id)})
    session = Mock()
    capacity.maintenance.return_value = "held"
    session.scalar.return_value = None
    assert lab.reserve_maintenance(session, row, body, capacity) == ("held", False)
    capacity.maintenance.assert_called_once_with(row.tenant_id, row.id, body.operation, "busy")
    lease_query = session.scalar.call_args_list[0].args[0]
    assert any(isinstance(values, list) and "refunded" in values and "active" not in values
               for values in lease_query.compile().params.values())
    capacity.reset_mock()
    row.sell_state = "selling"
    session.scalar.return_value = uuid4()
    capacity.maintenance.return_value = "occupied"
    assert lab.reserve_maintenance(session, row, body, capacity) == ("occupied", False)
    capacity.maintenance.assert_called_once_with(row.tenant_id, row.id, body.operation, "busy")
    session.scalar.return_value = None
    capacity.maintenance.return_value = "held"
    assert lab.reserve_maintenance(session, row, body, capacity) == ("held", True)
    row.admin_selling_hold = True
    capacity.maintenance.return_value = "released"
    body.action = "release"
    assert lab.reserve_maintenance(session, row, body, capacity) == ("released", False)


def test_release_maintenance_after_retirement_without_acquire_guards():
    now = datetime.now(UTC)
    row = SimpleNamespace(
        id=uuid4(), tenant_id=UUID(lab.TENANT), host_name="macmini-1", enrolled=False,
        lab=False, archived_at=now, leaser_selling_hold=False, admin_selling_hold=False,
        reboot_required=False, path_b_state="suspended", sell_state="off")
    body = lab.MaintenanceRequest(
        alias=row.host_name, issued=int(time.time()), signature="", device_id=row.id,
        operation=uuid4(), action="release")
    capacity = Mock(devices={(row.tenant_id, row.id)})
    capacity.maintenance.return_value = "released"
    session = Mock()
    assert lab.reserve_maintenance(session, row, body, capacity) == ("released", False)
    capacity.maintenance.assert_called_once_with(row.tenant_id, row.id, body.operation, "release")
    session.scalar.assert_not_called()


def test_release_slot_query_includes_retired_and_closing_devices(monkeypatch):
    monkeypatch.setattr(lab, "aliases", lambda: ["macmini-1"])
    device_id = uuid4()
    now = datetime.now(UTC)
    for archived_at, owner_close in ((now, None), (None, now)):
        row = SimpleNamespace(
            id=device_id, host_name="macmini-1", archived_at=archived_at,
            owner_close_requested_at=owner_close)
        session = Mock()
        session.scalar.return_value = row
        body = lab.MaintenanceRequest(
            alias="macmini-1", issued=int(lab.time.time()), signature="", device_id=device_id,
            operation=uuid4(), action="release")
        assert lab.load_test_slot(session, body) is row
        query = session.scalar.call_args.args[0]
        compiled = str(query.compile(compile_kwargs={"literal_binds": True}))
        assert "archived_at IS NULL" not in compiled
        assert "owner_close_requested_at IS NULL" not in compiled


def test_acquire_slot_query_excludes_retired_and_closing_devices(monkeypatch):
    monkeypatch.setattr(lab, "aliases", lambda: ["halo395-1"])
    session = Mock()
    session.scalar.return_value = None
    body = lab.MaintenanceRequest(
        alias="halo395-1", issued=int(lab.time.time()), signature="", device_id=uuid4(),
        operation=uuid4(), action="acquire")
    with pytest.raises(HTTPException) as error:
        lab.load_test_slot(session, body)
    assert error.value.status_code == 404
    query = session.scalar.call_args.args[0]
    compiled = str(query.compile(compile_kwargs={"literal_binds": True}))
    assert "archived_at IS NULL" in compiled
    assert "owner_close_requested_at IS NULL" in compiled


@pytest.mark.parametrize("maintenance_release", [True, False])
async def test_maintenance_release_skips_device_ban_only(monkeypatch, maintenance_release):
    from api.domain.operator import bans as ban_module
    from hypermesh_service import host_registration
    from hypermesh_service.startup_capacity import HOST_SUBJECT

    device = uuid4()
    tenant = UUID(lab.TENANT)
    monkeypatch.setenv("PLANE_TEST_LAB_CONTROLLER_SPKI", "configured")
    monkeypatch.setattr(lab, "aliases", lambda: ["macmini-1"])
    from hypermesh_service import device_access
    org = AsyncMock(return_value=UUID(lab.PRIMARY))
    monkeypatch.setattr(device_access, "session_host_org", org)
    monkeypatch.setattr(host_registration, "owner", org)
    ban_book = Mock()
    ban_book.active_row = Mock(side_effect=lambda tid, kind, subject: object() if kind == "device" else None)
    monkeypatch.setattr(ban_module, "ban_book", lambda: ban_book)
    banned = AsyncMock(return_value=True)
    from hypermesh_service import identity_authority
    monkeypatch.setattr(identity_authority, "subject_banned", banned)

    if maintenance_release:
        await lab.check_authority(tenant, device, maintenance_release=True)
        banned.assert_not_awaited()
    else:
        with pytest.raises(HTTPException) as error:
            await lab.check_authority(tenant, device)
        assert error.value.status_code == 403


def test_maintenance_reports_overlapping_reasons_without_reserving():
    row = SimpleNamespace(id=uuid4(), tenant_id=UUID(lab.TENANT), host_name="halo495-1", enrolled=True,
                          lab=True, leaser_selling_hold=True, admin_selling_hold=False, reboot_required=True,
                          path_b_state="suspended", sell_state="paused")
    session = Mock()
    session.scalar.side_effect = [uuid4(), uuid4()]
    assert lab.maintenance_blockers(session, row, row.host_name) == [
        "sell_state", "selling_hold", "reboot_required", "suspended", "live_lease", "pending_job"]


@pytest.mark.parametrize("alias", ["halo395-1", "halo495-1"])
def test_signed_legacy_update_reserves_without_clearing_reboot(alias):
    row = SimpleNamespace(id=uuid4(), tenant_id=UUID(lab.TENANT), host_name=alias, enrolled=True,
                          lab=True, leaser_selling_hold=False, admin_selling_hold=False, reboot_required=True,
                          path_b_state="uncertified", sell_state="n/a")
    body = lab.MaintenanceRequest(alias=alias, device_id=row.id, issued=int(time.time()),
                                  operation=uuid4(), action="recover-287", signature="")
    health = dict(build_channel="test", build_version="0.0.287", build_number=287,
                  received_at=datetime.now(UTC), lease_container_count=0)
    session = Mock()
    capacity = Mock(devices={(row.tenant_id, row.id)})

    def reserve(expected, result="held", *, lease=None, job=None, **changes):
        session.scalar.side_effect = [lease, job, SimpleNamespace(**(health | changes))]
        capacity.maintenance.return_value = result
        response = lab.reserve_maintenance(session, row, body, capacity)
        capacity.maintenance.assert_called_with(row.tenant_id, row.id, body.operation, expected)
        assert row.reboot_required
        return response

    assert b"/recover-287/" in body.message()
    assert body.model_copy(update={"action": "acquire"}).message() != body.message()
    assert reserve("acquire") == ("held", True)
    assert reserve("acquire", "occupied") == ("occupied", False)
    for change in (dict(build_channel="prod"), dict(build_number=319), dict(build_version="0.0.319"),
                   dict(received_at=datetime.now(UTC) - timedelta(minutes=3)), dict(lease_container_count=1),
                   dict(lease_container_count=None), dict(lease=uuid4()), dict(job=uuid4())):
        assert reserve("busy", **change) == ("held", False)
    for field, value in (("admin_selling_hold", True), ("leaser_selling_hold", True), ("lab", False),
                         ("enrolled", False), ("sell_state", "paused"), ("path_b_state", "suspended")):
        with patch.object(row, field, value):
            assert reserve("busy", "occupied") == ("occupied", False)
    assert not lab.legacy_halo_update(session, row, "macmini-1", [])
    body.action = "acquire"
    assert reserve("busy") == ("held", False)


def test_reboot_reservation_keeps_holds_and_requires_idle_draining_halo():
    row = SimpleNamespace(id=uuid4(), tenant_id=UUID(lab.TENANT), host_name="halo395-1", enrolled=True,
                          lab=True, leaser_selling_hold=False, admin_selling_hold=False, reboot_required=True,
                          path_b_state="uncertified", sell_state="draining")
    body = lab.MaintenanceRequest(alias=row.host_name, device_id=row.id, issued=int(time.time()),
                                  operation=uuid4(), action="reserve-reboot", signature="")
    session = Mock()
    capacity = Mock(devices={(row.tenant_id, row.id)})

    def reserve(expected, result="held", *, lease=None, job=None, **overrides):
        health = dict(build_channel="test", received_at=datetime.now(UTC), lease_container_count=0)
        session.scalar.side_effect = [lease, job, SimpleNamespace(**(health | overrides))]
        capacity.maintenance.return_value = result
        response = lab.reserve_maintenance(session, row, body, capacity)
        capacity.maintenance.assert_called_with(row.tenant_id, row.id, body.operation, expected)
        return response

    assert b"/reserve-reboot/" in body.message()
    assert reserve("acquire") == ("held", True)
    assert reserve("acquire", "occupied") == ("occupied", False)
    for change in (dict(lease=uuid4()), dict(job=uuid4()), dict(lease_container_count=None),
                   dict(lease_container_count=1), dict(build_channel="prod"),
                   dict(received_at=datetime.now(UTC) - timedelta(minutes=3))):
        assert reserve("busy", **change) == ("held", False)
    for field, value in (("sell_state", "paused"), ("admin_selling_hold", True),
                         ("leaser_selling_hold", True), ("path_b_state", "suspended"),
                         ("reboot_required", False), ("enrolled", False), ("lab", False)):
        with patch.object(row, field, value):
            assert reserve("busy") == ("held", False)
    with patch.object(body, "alias", "halo495-1"), patch.object(row, "host_name", "halo495-1"):
        assert reserve("busy") == ("held", False)
    body.action = "acquire"
    assert reserve("busy") == ("held", False)
    body.action = "release"
    assert reserve("release", "released") == ("released", False)
    assert row.reboot_required and row.sell_state == "draining"
