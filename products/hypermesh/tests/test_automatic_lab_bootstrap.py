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


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", ["agx64-1", "j4012-1", "macmini-1", "halo395-1", "halo495-1"])
async def test_managed_lab_admission(monkeypatch, alias):
    from hypermesh_service import managed_lab_fixture as fixture
    from hypermesh_service import lab_hosts

    tenant, org = uuid.UUID(fixture.TENANT), uuid.UUID(fixture.PRIMARY)
    monkeypatch.setenv("PLANE_TEST_MARKETPLACE_FIXTURE", f"{tenant},{org}")
    monkeypatch.setenv("PLANE_TEST_MANAGED_LABS", json.dumps([alias]))
    monkeypatch.setenv("HYPERMESH_MANAGED_FLEET_BINDING", json.dumps(dict(
        tenant_id=str(tenant), host_org_id=str(org), aliases=[alias], shared_aliases=[alias])))
    monkeypatch.setenv("HYPERMESH_NETWORK_ID", "hyperme.sh")
    host = SimpleNamespace(
        tenant_id=tenant, host_org_id=org, id=uuid.uuid4(), class_id=fixture.CLASSES[alias],
        host_name=alias, serial="managed-fleet:shared:" + alias, enrolled=True, archived_at=None,
        device_secret_hash="a"*64, enroll_token_used_hash="b"*64, wg_public_key="fixture",
        lab=False, sell_state="n/a", role="host", host_type="model", loaded_instance_state="none",
        loaded_catalog_id=None, path_a={"intake_result": "accepted"}, path_b_state="uncertified",
        observed_environment_hash="c"*64, hardware_shape_signature="d"*64,
        admin_selling_hold=False, leaser_selling_hold=False, reboot_required=False,
        required_certification_protocol=None)
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "production")
    assert not fixture.matches(host)
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    for field, value in (("host_name", "wrong"), ("serial", "installation:" + alias),
                         ("host_org_id", uuid.uuid4()), ("class_id", "other"), ("enrolled", False)):
        assert not fixture.matches(SimpleNamespace(**(vars(host) | {field: value})))
    health = SimpleNamespace(received_at=datetime.now(UTC), certification_protocols=["sustained-decode-v2"])
    session = SimpleNamespace(add=Mock(), flush=AsyncMock())

    @asynccontextmanager
    async def transaction(_tenant):
        yield session

    monkeypatch.setattr(lab_hosts, "transaction", transaction)
    monkeypatch.setattr(bootstrap, "prepare_device_cert_convergence", Mock())
    session.scalar = AsyncMock(side_effect=[host, uuid.uuid4()])
    assert await bootstrap.reconcile(object(), host, now=datetime.now(UTC)) is None
    session.add.assert_not_called()
    host.sell_state = "paused"
    session.scalar = AsyncMock(side_effect=[host, None, None, health])
    assert await bootstrap.reconcile(object(), host, now=datetime.now(UTC)) is False
    session.add.assert_not_called()
    host.sell_state = "n/a"
    session.scalar = AsyncMock(side_effect=[host, None, None, health, None, None, None, None])
    assert await bootstrap.reconcile(object(), host, now=datetime.now(UTC))
    assert host.lab and host.sell_state == "n/a" and host.path_b_state == "uncertified"
    assert session.add.call_args.args[0].id == fixture.request_id(host)
    assert bool(host.required_certification_protocol) == (host.class_id in {"agx-large", "nx-volume"})


@pytest.mark.parametrize("alias", ["agx64-1", "j4012-1"])
def test_verified_automatic_result_publishes_current_test_pair(monkeypatch, alias):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from sqlalchemy.dialects.postgresql import dialect
    from hypermesh_service import benchmark_matrix as matrix, managed_lab_fixture as fixture
    from hypermesh_service.certified_pairs import certified_device_catalog_pairs
    from hypermesh_service.domain.models import JobKind, JobStatus, PathBState, ScorecardRecord
    from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME

    tenant, owner = uuid.UUID(fixture.TENANT), uuid.UUID(fixture.PRIMARY)
    monkeypatch.setenv("HYPERMESH_NETWORK_ID", "hyperme.sh")
    monkeypatch.setenv("PLANE_TEST_MARKETPLACE_FIXTURE", f"{tenant},{owner}")
    monkeypatch.setenv("HYPERMESH_MANAGED_FLEET_BINDING", json.dumps(dict(
        tenant_id=str(tenant), host_org_id=str(owner), aliases=[alias], shared_aliases=[alias])))
    monkeypatch.setenv("PLANE_TEST_MANAGED_LABS", json.dumps([alias]))
    now = datetime.now(UTC)
    env = "sha256:" + "a" * 64
    device = SimpleNamespace(id=uuid.uuid4(), tenant_id=tenant, host_org_id=owner, class_id=fixture.CLASSES[alias],
        serial="managed-fleet:shared:" + alias, host_name=alias, lab=True, enrolled=True, archived_at=None,
        observed_environment_hash=env, certified_environment_hash=env, path_b_state=PathBState.GREEN,
        last_path_b_at=now)
    entry = SimpleNamespace(id="sample", class_id=device.class_id, runtime="nvidia",
        file_hash="sha256:" + "d"*64, certified=True, benchmark_revision=uuid.uuid4())
    signer = Ed25519PrivateKey.generate()
    approval = dict(verifier_public_key=signer.public_key().public_bytes_raw().hex(),
                    runtime_sha256="b"*64, runner_version="2", task="chat", min_sample_ms=60000, min_rate=10)
    binding = dict(class_id=device.class_id, owner_id=str(owner), hardware_shape_signature="shape",
                   model_revision=str(entry.benchmark_revision), backend=matrix.BACKEND[entry.runtime],
                   approval=approval, fleet_plan_id=str(uuid.uuid4()), automatic=True)
    sample = matrix.Measurement(revision_id=binding["model_revision"], file_hash=entry.file_hash,
        runtime_sha256="b"*64, runner_version="2", backend=matrix.BACKEND[entry.runtime], metric="tokens_per_second",
        rate=12, samples=3, passed=True, stub=False)
    evidence = dict(measurement=sample.model_dump(), sample_ms=60000, sustained=True, decode_tok_s=12,
                    image_hash=entry.file_hash, measured_at=now.isoformat())
    job = SimpleNamespace(id=uuid.uuid4(), tenant_id=tenant, device_id=device.id, environment_hash=env,
        catalog_id=entry.id, suite_id="pack-v1", runtime=entry.runtime, file_hash=entry.file_hash,
        image_hash=entry.file_hash, image_ref=SEEDED_LLAMA_RUNTIME, source_ref="sample", size_bytes=42,
        lab_binding=binding, status=JobStatus.PASSED, created_at=now, completed_at=now,
        certification_evidence=evidence, kind=JobKind.COMPACT_CERT, dispatch_skip_reason=None)
    evidence["measurement"]["signature"] = signer.sign(matrix.signed_measurement(job, evidence)).hex()
    authority = SimpleNamespace(lab=True, created_at=now)
    session = Mock()
    for tier, updated, alias_value, writes in (
        ("production", 1, alias, 1), ("test", 0, alias, 1),
        ("test", 1, "different", 1), ("test", 1, alias, 2),
    ):
        monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", tier)
        device.host_name = alias_value
        session.reset_mock()
        session.scalar.side_effect = [authority, device]
        session.execute.return_value.rowcount = updated
        matrix.publish(session, job)
        assert session.execute.call_count == writes
    written = session.execute.call_args.args[0].compile(dialect=dialect())
    assert "ON CONFLICT ON CONSTRAINT uq_hm_scorecard_device_catalog" in str(written)
    assert "recorded_at < excluded.recorded_at" in str(written)
    fields = {name: written.params[name] for name in ScorecardRecord.model_fields if name in written.params}
    card = ScorecardRecord(**fields)
    assert card.certification_job_id == job.id and card.decode_tok_s == 12 and card.sustained
    store = Mock()
    store.devices_for.return_value = {device.id: device}
    store.catalog_for.return_value = {entry.id: entry}
    store.jobs_for.return_value = {job.id: job}
    store.scorecards_for.return_value = {card.id: card}
    assert certified_device_catalog_pairs(store, tenant) == [(device, entry)]
    device.path_b_state = PathBState.UNCERTIFIED
    assert not certified_device_catalog_pairs(store, tenant)
    device.path_b_state = PathBState.GREEN
    entry.benchmark_revision = uuid.uuid4()
    assert not certified_device_catalog_pairs(store, tenant)
