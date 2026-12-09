"""Durable policy cannot disappear on reload, payment, enqueue or activation."""
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from hypermesh_service.domain.models import Lease, LeaseStatus
from hypermesh_service.leases import _enqueue_lease_start, lease_payable_before_start, maybe_activate_lease
from hypermesh_service.persist import MemoryPersistSession, _lease_from_row, _sql_row, dump_for_persist
from hypermesh_service.protection_registry import ApprovalInput, ProtectionBinding, approve
from hypermesh_service.seed import MARKETPLACE_TENANT_ID
from hypermesh_service.store import HypermeshStore, new_seeded_store


def protected_lease():
    return Lease(id=uuid.uuid4(), tenant_id=MARKETPLACE_TENANT_ID, kind="p1_hardware", status="offered", renter_user_id=uuid.uuid4(), class_id="agx-large", reserved_hours=1, created_at=datetime.now(UTC), protection_requirements=["physical_memory", "confidential_execution"])


def test_policy_survives_persist_and_legacy_rows_default_standard():
    lease = protected_lease()
    persistence = MemoryPersistSession()
    store = HypermeshStore(persistence)
    store.leases_for(lease.tenant_id)[lease.id] = lease
    restored = HypermeshStore(persistence).leases_for(lease.tenant_id)[lease.id]
    assert restored.protection_requirements == lease.protection_requirements
    assert restored.protection_policy_version == 1
    row = _sql_row("leases", dump_for_persist(lease))
    assert row["protection_requirements"] == lease.protection_requirements
    assert row["protection_policy_version"] == 1
    row.pop("protection_requirements")
    row.pop("protection_policy_version")
    assert _lease_from_row(row).protection_requirements == []


async def test_recovered_protected_lease_cannot_pay_enqueue_or_activate():
    store = new_seeded_store()
    lease = protected_lease()
    store.leases_for(lease.tenant_id)[lease.id] = lease
    assert not lease_payable_before_start(store, lease)
    with pytest.raises(HTTPException, match="409"):
        _enqueue_lease_start(store, lease)
    starting = lease.model_copy(update={"status": LeaseStatus.STARTING})
    store.leases_for(lease.tenant_id)[lease.id] = starting
    with pytest.raises(HTTPException, match="409"):
        await maybe_activate_lease(store, lease.tenant_id, lease.id)
    assert not store.jobs_for(lease.tenant_id)


def binding():
    return ProtectionBinding(boot_id="boot", hardware="board", firmware="bios", model_sha256="a"*64, runtime_sha256="b"*64, backend="cpu", context_tokens=4096)


@pytest.mark.parametrize("change", [{"boot_id":" "}, {"backend":"gpu"}, {"model_sha256":"bad"}, {"context_tokens":0}, {"extra":"ignored"}])
def test_binding_fails_closed(change):
    with pytest.raises(ValidationError):
        ProtectionBinding(**(binding().model_dump() | change))


@pytest.mark.parametrize("observed,expiry", [(-25, 1), (1, 2), (-1, -0.5), (-1, 24)])
def test_approval_rejects_bad_window_before_database_write(observed, expiry):
    now = datetime.now(UTC)
    evidence = ApprovalInput(device_id=uuid.uuid4(), mode="physical_memory", binding=binding(), evidence_sha256="c"*64, observed_at=now+timedelta(hours=observed), expires_at=now+timedelta(hours=expiry))
    session = Mock()
    with pytest.raises(ValueError):
        approve(session, MARKETPLACE_TENANT_ID, uuid.uuid4(), evidence, now=now)
    session.add.assert_not_called()


async def test_review_door_rejects_host_or_renter_credentials(http_client, tenant_headers, monkeypatch):
    from hypermesh_service import protection_routes
    principal = uuid.uuid4()
    monkeypatch.setenv("HYPERMESH_PROTECTION_REVIEW_TOKEN", "r"*32)
    monkeypatch.setenv("HYPERMESH_PROTECTION_REVIEWER_ID", str(principal))
    body = {"tenant_id":str(MARKETPLACE_TENANT_ID), "device_id":str(uuid.uuid4()), "binding":binding().model_dump()}
    response = await http_client.post("/api/v1/hypermesh/internal/protection/lookup", headers=tenant_headers, json=body)
    assert response.status_code == 401
    assert protection_routes.reviewer("r"*32) == principal
    monkeypatch.delenv("HYPERMESH_PROTECTION_REVIEW_TOKEN")
    with pytest.raises(HTTPException) as exc:
        protection_routes.reviewer("r"*32)
    assert exc.value.status_code == 503


@pytest.mark.parametrize("version", [0, 2, True, "1"])
def test_unknown_or_coerced_policy_version_is_rejected(version):
    from hypermesh_service.domain.models import LeaseCreate
    with pytest.raises(ValidationError):
        LeaseCreate(request_id=uuid.uuid4(), kind="p1_hardware", class_id="agx-large", protection_policy_version=version)
    with pytest.raises(ValidationError):
        Lease.model_validate(protected_lease().model_dump() | {"protection_policy_version":version})
