"""Real owner-chain migration, revocation, immutable records and tenant RLS."""
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from controlplane_db.models import Tenant
from hypermesh_service.models import HypermeshDevice, HypermeshLease, HypermeshProtectionApproval
from hypermesh_service.protection_registry import ApprovalInput, approve, approved_modes, revoke
from test_protection_registry import binding, protected_lease
from hypermesh_service.persist import _sql_row, dump_for_persist

pytest_plugins = ["registration_postgres"]
pytestmark = pytest.mark.integration


def test_registry_durable_exact_bindings_revocation_and_immutable_policy(migrated_postgres):
    engine = create_engine(migrated_postgres)
    tid, device, reviewer = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    now = datetime.now(UTC)
    evidence = ApprovalInput(device_id=device, mode="physical_memory", binding=binding(), evidence_sha256="c"*64, observed_at=now-timedelta(minutes=1), expires_at=now+timedelta(hours=1))
    with Session(engine) as s:
        s.add(Tenant(id=tid, name=f"protection-{tid}", is_active=True))
        s.flush()
        s.add(HypermeshDevice(id=device, tenant_id=tid, class_id="test", host_org_id=uuid.uuid4(), serial=str(device), path_a={"intake_result": "accepted", "sku": "test", "vendor": "test", "module": "test", "identity": "test"}, path_b_state="uncertified", loaded_instance_state="none", created_at=now))
        s.commit()
        with pytest.raises(ValueError, match="does not belong"):
            approve(s, uuid.uuid4(), reviewer, evidence, now=now)
        approval_id = approve(s, tid, reviewer, evidence, now=now)
        lease = protected_lease().model_copy(update={"tenant_id":tid, "device_id":device})
        s.add(HypermeshLease(**_sql_row("leases", dump_for_persist(lease))))
        s.commit()
    with Session(engine) as s:
        assert approved_modes(s, tid, device, binding(), now=now) == {"physical_memory"}
        assert not approved_modes(s, uuid.uuid4(), device, binding(), now=now)
        assert not approved_modes(s, tid, device, binding().model_copy(update={"boot_id":"reboot"}), now=now)
        assert not approved_modes(s, tid, device, binding(), now=evidence.expires_at)
        restored = s.get(HypermeshLease, lease.id)
        assert restored.protection_requirements == ["physical_memory", "confidential_execution"]
        restored.protection_requirements = []
        with pytest.raises(DBAPIError, match="immutable"):
            s.commit()
        s.rollback()
        with pytest.raises(DBAPIError, match="immutable"):
            s.execute(update(HypermeshProtectionApproval).where(HypermeshProtectionApproval.id==approval_id).values(evidence_sha256="d"*64))
            s.commit()
        s.rollback()
    with Session(engine) as s:
        assert revoke(s, tid, approval_id, reviewer, "firmware changed", now=now)
        s.commit()
    with Session(engine) as s:
        assert not approved_modes(s, tid, device, binding(), now=now)
        assert not revoke(s, tid, approval_id, reviewer, "second revocation", now=now)
        s.commit()
        with pytest.raises(DBAPIError, match="immutable"):
            s.execute(update(HypermeshProtectionApproval).where(HypermeshProtectionApproval.id==approval_id).values(revoked_at=None, revoked_by=None, revocation_reason=None))
        s.rollback()
    # Exercise policies as a non-superuser: the container owner bypasses RLS.
    role = "protection_" + uuid.uuid4().hex
    with engine.begin() as c:
        c.execute(text(f"CREATE ROLE {role}"))
        c.execute(text(f"GRANT USAGE ON SCHEMA public TO {role}"))
        c.execute(text(f"GRANT SELECT ON hypermesh_protection_approvals TO {role}"))
        c.execute(text(f"SET LOCAL ROLE {role}"))
        c.execute(text("SELECT set_config('app.current_tenant_id', :tid, true)"), {"tid":str(tid)})
        assert len(c.execute(select(HypermeshProtectionApproval.id)).all()) == 1
        c.execute(text("SELECT set_config('app.current_tenant_id', :tid, true)"), {"tid":str(uuid.uuid4())})
        assert not c.execute(select(HypermeshProtectionApproval.id)).all()
    engine.dispose()


async def test_review_api_records_configured_principal_and_commits_revocation(async_engine, monkeypatch):
    import httpx
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from hypermesh_service import protection_routes as routes
    maker = async_sessionmaker(async_engine, expire_on_commit=False)
    tid, device, reviewer = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    now = datetime.now(UTC)
    async with maker() as s:
        s.add(Tenant(id=tid, name=f"review-api-{tid}", is_active=True))
        await s.flush()
        s.add(HypermeshDevice(id=device, tenant_id=tid, class_id="test", host_org_id=uuid.uuid4(), serial=str(device), path_a={"intake_result": "accepted", "sku": "test", "vendor": "test", "module": "test", "identity": "test"}, path_b_state="uncertified", loaded_instance_state="none", created_at=now))
        await s.commit()
    monkeypatch.setattr(routes, "get_session_maker", lambda: maker)
    monkeypatch.setenv("HYPERMESH_PROTECTION_REVIEW_TOKEN", "r"*32)
    monkeypatch.setenv("HYPERMESH_PROTECTION_REVIEWER_ID", str(reviewer))
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/v1")
    prefix = "/api/v1/hypermesh/internal/protection"
    headers = {"X-Protection-Review-Token":"r"*32}
    body = {"tenant_id":str(tid), "device_id":str(device), "mode":"physical_memory", "binding":binding().model_dump(), "evidence_sha256":"c"*64, "observed_at":now.isoformat(), "expires_at":(now+timedelta(hours=1)).isoformat()}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as client:
        assert (await client.post(prefix+"/approvals", json=body)).status_code == 401
        assert (await client.post(prefix+"/approvals", headers=headers, json=body | {"reviewed_by":str(uuid.uuid4())})).status_code == 422
        created = await client.post(prefix+"/approvals", headers=headers, json=body)
        assert created.status_code == 201, created.text
        approval_id = created.json()["approval_id"]
        assert not created.json()["placement_enabled"]
        lookup = {k:body[k] for k in ("tenant_id", "device_id", "binding")}
        assert (await client.post(prefix+"/lookup", headers=headers, json=lookup)).json()["approved_modes"] == ["physical_memory"]
        wrong = lookup | {"binding":binding().model_dump() | {"firmware":"changed"}}
        assert (await client.post(prefix+"/lookup", headers=headers, json=wrong)).json()["approved_modes"] == []
        async with maker() as s:
            decision = await s.get(HypermeshProtectionApproval, uuid.UUID(approval_id))
            assert decision.reviewed_by == reviewer
        revoked = await client.post(prefix+f"/approvals/{approval_id}/revoke", headers=headers, json={"tenant_id":str(tid),"reason":"firmware changed"})
        assert revoked.json()["revoked"]
        assert (await client.post(prefix+"/lookup", headers=headers, json=lookup)).json()["approved_modes"] == []
