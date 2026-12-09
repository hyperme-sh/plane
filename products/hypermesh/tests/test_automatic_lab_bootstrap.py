"""Deployment-owned TEST lab declarations, admission and heartbeat retry contracts."""
import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from hypermesh_service import declared_labs as bootstrap


@pytest.fixture
def setup(monkeypatch):
    device = SimpleNamespace(id=uuid.uuid4(), tenant_id=uuid.uuid4(), class_id='nx-volume', lab=False)
    declaration = dict(schema_version=1, network='hyperme.sh', hosts=[dict(
        tenant_id=str(device.tenant_id), device_id=str(device.id), request_id=str(uuid.uuid4()), class_id=device.class_id)])
    monkeypatch.setenv('HYPERMESH_DEPLOYMENT_TIER', 'test')
    monkeypatch.setenv('HYPERMESH_NETWORK_ID', 'hyperme.sh')
    monkeypatch.setenv('HYPERMESH_TEST_LAB_BOOTSTRAP', json.dumps(declaration))
    change = AsyncMock()
    @asynccontextmanager
    async def transaction(tenant):
        assert tenant == device.tenant_id
        yield 'locked-owner-session'
    monkeypatch.setattr(bootstrap.lab_hosts, 'transaction', transaction)
    monkeypatch.setattr(bootstrap.lab_hosts, 'change', change)
    prepare = Mock()
    monkeypatch.setattr(bootstrap, 'prepare_device_cert_convergence', prepare)
    return device, declaration, change, prepare


@pytest.mark.asyncio
@pytest.mark.parametrize('tier', ['', 'prod', 'production', 'TEST'])
async def test_declarations_never_enable_outside_explicit_test(setup, monkeypatch, tier):
    device, _, change, prepare = setup
    monkeypatch.setenv('HYPERMESH_DEPLOYMENT_TIER', tier)
    assert await bootstrap.reconcile(object(), device, now=datetime.now(UTC)) is None
    change.assert_not_awaited()
    prepare.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('mutation', ['absent', 'invalid', 'network', 'tenant', 'device', 'class', 'duplicate', 'unknown-field'])
async def test_invalid_or_unbound_declarations_do_not_grant_authority(setup, monkeypatch, mutation):
    device, declaration, change, prepare = setup
    if mutation == 'network': declaration['network'] = 's3r.ch'
    if mutation in ('tenant', 'device'): declaration['hosts'][0][mutation+'_id'] = str(uuid.uuid4())
    if mutation == 'class': declaration['hosts'][0]['class_id'] = 'agx-large'
    if mutation == 'duplicate': declaration['hosts'] *= 2
    if mutation == 'unknown-field': declaration['hosts'][0]['skip_admission'] = True
    raw = '' if mutation == 'absent' else '{' if mutation == 'invalid' else json.dumps(declaration)
    monkeypatch.setenv('HYPERMESH_TEST_LAB_BOOTSTRAP', raw)
    assert await bootstrap.reconcile(object(), device, now=datetime.now(UTC)) is None
    change.assert_not_awaited()
    prepare.assert_not_called()


@pytest.mark.asyncio
async def test_declared_host_uses_stable_audited_owner_transaction(setup):
    device, declaration, change, prepare = setup
    store = object()
    now = datetime.now(UTC)
    change.side_effect = lambda *args, **kwargs: prepare.assert_called_once_with(store, device, now=now)
    assert await bootstrap.reconcile(store, device, now=now)
    args, kwargs = change.call_args
    assert args[:3] == ('locked-owner-session', device.tenant_id, device.id)
    assert str(args[3].request_id) == declaration['hosts'][0]['request_id']
    assert args[3].expected_lab is False and args[3].lab is True
    assert args[4] == 'plane:test-lab-bootstrap:v1'
    assert kwargs == {'required_protocol':'sustained-decode-v2', 'expected_class_id':'nx-volume'}
    device.lab = True
    assert await bootstrap.reconcile(store, device, now=now) is None
    assert change.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [403, 404, 409, 503])
async def test_busy_superseded_and_unavailable_owner_defer_heartbeat(setup, status):
    device, _, change, _ = setup
    change.side_effect = HTTPException(status, 'bounded refusal')
    assert await bootstrap.reconcile(object(), device, now=datetime.now(UTC)) is False
    assert device.lab is False
    assert change.await_count == 1

@pytest.mark.asyncio
async def test_superseded_declaration_allows_normal_renewal(setup):
    device, _, change, _ = setup
    change.side_effect = HTTPException(409, 'Lab designation was superseded')
    assert await bootstrap.reconcile(object(), device, now=datetime.now(UTC)) is None
    change.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("stale_environment", [False, True])
async def test_heartbeat_renews_certification_when_lab_admission_is_deferred(
        monkeypatch, program_client, stale_environment):
    from datetime import timedelta

    from host_fixture import FYBER_AGX_DEVICE_ID
    from hypermesh_service import lab_hosts
    from hypermesh_service.certification_convergence import CERT_JOB_PENDING_MAX_AGE
    from hypermesh_service.domain.models import AgentHeartbeatRequest, JobKind, JobStatus, PathBState
    from hypermesh_service.interfaces.api import routes
    from hypermesh_service.recertification import renew_if_due
    from hypermesh_service.seed import MARKETPLACE_TENANT_ID
    from hypermesh_service.store import new_seeded_store

    store = new_seeded_store()
    app = SimpleNamespace(state=SimpleNamespace(hm_store=store))
    now = datetime.now(UTC)
    environment_hash = "sha256:" + "a" * 64
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID].model_copy(update={
        "enrolled": True, "lab": False, "path_b_state": PathBState.GREEN,
        "last_path_b_at": now - timedelta(seconds=1),
        "observed_environment_hash": environment_hash,
        "certified_environment_hash": "sha256:" + "b" * 64,
    })
    store.devices_for(device.tenant_id)[device.id] = device
    await renew_if_due(store, device, now=now, program=program_client)
    job = next(job for job in store.jobs_for(device.tenant_id).values()
               if job.device_id == device.id and job.kind is JobKind.COMPACT_CERT and job.status is JobStatus.PENDING)
    if not stale_environment:
        store.jobs_for(device.tenant_id)[job.id] = job.model_copy(
            update={"created_at": now - CERT_JOB_PENDING_MAX_AGE}
        )
    jobs_before = set(store.jobs_for(device.tenant_id))
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    monkeypatch.setenv("HYPERMESH_NETWORK_ID", "hyperme.sh")
    request_id = uuid.uuid4()
    monkeypatch.setenv("HYPERMESH_TEST_LAB_BOOTSTRAP", json.dumps({
        "schema_version": 1, "network": "hyperme.sh", "hosts": [{
            "tenant_id": str(device.tenant_id), "device_id": str(device.id),
            "class_id": device.class_id, "request_id": str(request_id),
        }],
    }))

    @asynccontextmanager
    async def transaction(tenant):
        assert tenant == device.tenant_id
        yield None

    async def change(_session, tenant, device_id, body, _subject, **kwargs):
        assert body.request_id == request_id
        if store.jobs_for(tenant)[job.id].status is JobStatus.PENDING:
            assert stale_environment
            raise HTTPException(409, "Reconcile host work before changing lab designation")
        assert store.jobs_for(tenant)[job.id].status is JobStatus.FAILED
        assert store.device_health_for(tenant)[device_id].certification_protocols == ["sustained-decode-v2"]
        current = store.devices_for(tenant)[device_id]
        store.devices_for(tenant)[device_id] = current.model_copy(
            update={"lab": True, "required_certification_protocol": kwargs["required_protocol"]}
        )

    renewed = []

    async def renew(store, updated, *, now, program, **options):
        renewed.append((updated.lab, updated.required_certification_protocol))
        if not updated.lab:
            await renew_if_due(store, updated, now=now, program=program_client, **options)

    monkeypatch.setattr(lab_hosts, "transaction", transaction)
    monkeypatch.setattr(lab_hosts, "change", change)
    monkeypatch.setattr("hypermesh_service.recertification.renew_if_due", renew)
    monkeypatch.setattr(routes, "_require_device_auth", AsyncMock(return_value=device))
    observed = "sha256:" + "b" * 64 if stale_environment else environment_hash
    body = AgentHeartbeatRequest(device_id=device.id, environment_hash=observed,
        health={"certification_protocols": ["sustained-decode-v2"]})
    response = await routes.agent_heartbeat(SimpleNamespace(app=app), body)
    assert response.device_id == device.id
    if stale_environment:
        jobs = store.jobs_for(device.tenant_id)
        replacements = [jobs[job_id] for job_id in set(jobs) - jobs_before]
        assert len(replacements) == 1
        assert replacements[0].device_id == device.id
        assert replacements[0].status is JobStatus.PENDING
        assert replacements[0].environment_hash == observed
        assert renewed == [(False, None)]
        assert jobs[job.id].dispatch_skip_reason == "Software changed before certification completed"
        assert jobs[job.id].result_effects_completed_at is not None
        assert not store.devices_for(device.tenant_id)[device.id].lab
    else:
        assert renewed == [(True, "sustained-decode-v2")]
