"""Failed host-start results delegate to the durable settlement contract."""
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid
import pytest
from hypermesh_service import leases
from hypermesh_service.domain.models import CertJob, JobKind, LeaseStatus


@pytest.mark.asyncio
@pytest.mark.parametrize('reported_pass,lease_status,settles', [
    (False, LeaseStatus.STARTING, True),
    (True, LeaseStatus.STARTING, True),  # Wrong assigned-model hash rejects start.
    (False, LeaseStatus.ACTIVE, False),
    (False, LeaseStatus.FAILED, False),
])
async def test_rejected_start_settles_only_starting_lease(monkeypatch, reported_pass, lease_status, settles):
    tenant,device,identifier=uuid.uuid4(),uuid.uuid4(),uuid.uuid4()
    job=CertJob(id=uuid.uuid4(),tenant_id=tenant,device_id=device,kind=JobKind.LEASE_START,
                created_at=datetime.now(UTC),lease_id=identifier,file_hash='sha256:'+'b'*64)
    jobs={job.id:job}
    store=SimpleNamespace(reload_host_eligibility=lambda *a,**k:None,
        jobs_for=lambda _:jobs, devices_for=lambda _:{device:object()}, catalog_for=lambda _: {},
        leases_for=lambda _:{identifier:SimpleNamespace(id=identifier,status=lease_status)})
    monkeypatch.setattr(leases,'write_transition',lambda store,table,row:jobs.update({row.id:row}))
    settle=AsyncMock();monkeypatch.setattr(leases,'fail_lease',settle)
    payment=object()
    result=await leases.apply_job_result(store,tenant,job,passed=reported_pass,
        image_hash='sha256:'+'a'*64,result_device_id=device,payment=payment)
    assert result.status.value=='failed'
    if settles:
        settle.assert_awaited_once_with(store,tenant,identifier,reason='host_start_failed',payment=payment)
    else: settle.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_start_retries_interrupted_settlement(monkeypatch):
    tenant,device,identifier=uuid.uuid4(),uuid.uuid4(),uuid.uuid4()
    job=CertJob(id=uuid.uuid4(),tenant_id=tenant,device_id=device,kind=JobKind.LEASE_START,
                created_at=datetime.now(UTC),lease_id=identifier)
    jobs={job.id:job}; live=SimpleNamespace(id=identifier,status=LeaseStatus.STARTING)
    store=SimpleNamespace(reload_host_eligibility=lambda *a,**k:None,
        jobs_for=lambda _:jobs,devices_for=lambda _:{device:object()},leases_for=lambda _:{identifier:live})
    monkeypatch.setattr(leases,'write_transition',lambda store,table,row:jobs.update({row.id:row}))
    async def settled(*args,**kwargs): live.status=LeaseStatus.FAILED
    settle=AsyncMock(side_effect=RuntimeError('temporary owner refusal'))
    monkeypatch.setattr(leases,'fail_lease',settle)
    async def report():
        return await leases.apply_job_result(store,tenant,job,passed=False,image_hash='sha256:'+'a'*64)
    with pytest.raises(RuntimeError): await report()
    settle.side_effect=settled
    await report(); await report()
    assert settle.await_count==2


@pytest.mark.asyncio
async def test_failure_refreshes_lease_from_other_replica(monkeypatch):
    from hypermesh_service.domain.models import JobStatus
    tenant,identifier=uuid.uuid4(),uuid.uuid4()
    job=CertJob(id=uuid.uuid4(),tenant_id=tenant,device_id=uuid.uuid4(),kind=JobKind.LEASE_START,
                status=JobStatus.FAILED,created_at=datetime.now(UTC),lease_id=identifier)
    cached={}
    def refresh(tid, *, tables):
        assert tid==tenant and tables==('leases',)
        cached[identifier]=SimpleNamespace(id=identifier,status=LeaseStatus.STARTING)
    store=SimpleNamespace(reload_host_eligibility=refresh,leases_for=lambda _:cached)
    settle=AsyncMock();monkeypatch.setattr(leases,'fail_lease',settle)
    await leases.settle_failed_start(store,tenant,job,payment='owner')
    settle.assert_awaited_once_with(store,tenant,identifier,reason='host_start_failed',payment='owner')


@pytest.mark.asyncio
async def test_duplicate_private_failure_retries_through_result_route(monkeypatch):
    from hypermesh_service.interfaces.api import routes
    from hypermesh_service.domain.models import JobStatus
    from fastapi import HTTPException
    tenant=uuid.uuid4()
    job=CertJob(id=uuid.uuid4(),tenant_id=tenant,device_id=uuid.uuid4(),kind=JobKind.LEASE_START,
                status=JobStatus.FAILED,created_at=datetime.now(UTC),lease_id=uuid.uuid4(),
                source_ref='hmblob:assigned',image_hash='sha256:'+'a'*64)
    body=SimpleNamespace(passed=False,image_hash=job.image_hash)
    store=SimpleNamespace(jobs={})
    monkeypatch.setattr(routes,'_payment',lambda request:'owner')
    settle=AsyncMock(side_effect=[RuntimeError('temporary owner refusal'),None])
    monkeypatch.setattr(leases,'settle_failed_start',settle)
    async def report(): return await routes._apply_agent_job_result(None,store,tenant,job.id,job,body)
    with pytest.raises(RuntimeError): await report()
    assert await report() is job
    assert settle.await_count==2
    settle.assert_awaited_with(store,tenant,job,payment='owner')
    body.image_hash='sha256:'+'b'*64
    with pytest.raises(HTTPException) as error: await report()
    assert error.value.status_code==409 and settle.await_count==2
