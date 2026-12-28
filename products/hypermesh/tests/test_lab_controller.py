import base64
import time
from types import SimpleNamespace
from unittest.mock import Mock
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
