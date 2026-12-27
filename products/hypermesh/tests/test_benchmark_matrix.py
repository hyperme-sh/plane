from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hypermesh_service.benchmark_matrix import BACKEND, Measurement, qualifies, signed_measurement
from hypermesh_service.fleet_management import ModelRevision


@pytest.mark.parametrize("hardware,runtime", [
    ("fyber-agx-orin-64gb", "nvidia"), ("thor", "nvidia"),
    ("amd-ryzen-ai-max-395", "vulkan"), ("amd-ryzen-ai-max-495", "rocm"),
    ("apple-silicon", "metal"), ("radxa-rock-5", "cpu"),
])
def test_current_sustained_scorecard(monkeypatch, hardware, runtime):
    import json
    policy = dict(runtime_sha256="a"*64, collector_commit="b"*40)
    monkeypatch.setenv("HYPERMESH_NATIVE_METAL_POLICY", json.dumps(policy))
    signer = Ed25519PrivateKey.generate()
    approval = dict(verifier_public_key=signer.public_key().public_bytes_raw().hex(), runtime_sha256="a"*64, runner_version="2", task="chat",
                    min_sample_ms=60000, min_rate=10.0)
    revision = ModelRevision(revision_id=uuid4(), model_id="test", title="test",
        source_ref="bartowski/model@" + "a"*40 + "/model.gguf", file_hash="sha256:"+"a"*64,
        size_bytes=1234, context_tokens=4096, runtime=runtime,
        runtime_image=None if runtime == "metal" else "ghcr.io/hyperme-sh/llama-runtime:latest",
        classes=[hardware], bundles=["pack-v1"], approval=approval)
    backend = BACKEND.get(runtime, runtime)
    job = SimpleNamespace(id=uuid4(), tenant_id=uuid4(), device_id=uuid4(), environment_hash="env",
        catalog_id=revision.model_id, suite_id="pack-v1", runtime=runtime, file_hash=revision.file_hash, image_ref=revision.runtime_image,
        lab_binding=dict(class_id=revision.classes[0], approval=approval, model_revision=str(revision.revision_id), backend=backend))
    data = Measurement(**policy, file_hash=job.file_hash, revision_id=str(revision.revision_id),
        runner_version="2", backend=backend, metric="tokens_per_second", rate=12.0,
        samples=3, passed=True, stub=False)
    evidence = dict(image_hash=job.file_hash, measurement=data.model_dump(), sample_ms=60000,
                    decode_tok_s=12.0, sustained=True)
    assert not qualifies(job, evidence)
    evidence["measurement"]["signature"] = signer.sign(signed_measurement(job, evidence)).hex()
    assert qualifies(job, evidence)
    assert not qualifies(job, {**evidence, "sample_ms": 120000})
    assert not qualifies(SimpleNamespace(**(vars(job) | {"id": uuid4()})), evidence)
    for change in (dict(stub=True), dict(passed=False), dict(backend="other"),
                   dict(file_hash="sha256:"+"b"*64), dict(runtime_sha256="c"*64)):
        changed = {**evidence, "measurement": {**data.model_dump(), **change}}
        changed["measurement"]["signature"] = signer.sign(signed_measurement(job, changed)).hex()
        assert not qualifies(job, changed)
    assert not qualifies(job, {**evidence, "sustained": False})


@pytest.mark.asyncio
@pytest.mark.parametrize("hardware,runtime,task,metric", [
    ("agx-large", "nvidia", "chat", "tokens_per_second"),
    ("amd-ryzen-ai-max-395", "vulkan", "vision", "frames_per_second"),
    ("amd-ryzen-ai-max-495", "rocm", "embedding", "embeddings_per_second"),
    ("apple-silicon", "metal", "chat", "tokens_per_second"),
    ("radxa-orion-o6n", "cpu", "speech", "audio_seconds_per_second"),
])
async def test_revision_dispatch_and_evidence(monkeypatch, hardware, runtime, task, metric):
    from datetime import UTC, datetime
    import json
    from unittest.mock import AsyncMock, Mock
    from hypermesh_service import fleet_benchmarks as fleet
    from hypermesh_service.benchmark_matrix import draft, publish
    from hypermesh_service.cert_workload import agent_workload
    from hypermesh_service.scorecard import record_scorecard

    pins = dict(runtime_sha256="b"*64, collector_commit="c"*40)
    monkeypatch.setenv("HYPERMESH_NATIVE_METAL_POLICY", json.dumps(pins))
    signer = Ed25519PrivateKey.generate()
    policy = dict(verifier_public_key=signer.public_key().public_bytes_raw().hex(), runtime_sha256=pins["runtime_sha256"], runner_version="2", task=task,
                  min_sample_ms=30000, min_rate=2.0)
    model = ModelRevision(revision_id=uuid4(), model_id="candidate", title="candidate",
        source_ref="bartowski/model@" + "a"*40 + "/model.gguf", file_hash="sha256:"+"a"*64,
        size_bytes=1234, context_tokens=4096, runtime=runtime,
        runtime_image=None if runtime == "metal" else "ghcr.io/hyperme-sh/llama-runtime:latest",
        classes=[hardware], bundles=["pack-v1"], approval=policy)
    tenant, owner = uuid4(), uuid4()
    session = Mock(scalar=AsyncMock(return_value=None), execute=AsyncMock())
    await draft(session, tenant, model)
    session.execute = Mock()
    entry = session.add.call_args.args[0]
    assert entry.certified is False and entry.benchmark_revision == model.revision_id
    device = SimpleNamespace(id=uuid4(), tenant_id=tenant, host_org_id=owner, class_id=hardware,
        enrolled=True, role="host", lab=True, archived_at=None, host_type="model",
        reboot_required=False, admin_selling_hold=False, leaser_selling_hold=False,
        sell_state="selling", loaded_instance_state="none", loaded_catalog_id=None,
        observed_environment_hash="sha256:"+"d"*64, hardware_shape_signature="shape",
        serial="serial", owner_close_requested_at=None, required_certification_protocol=None)
    target = SimpleNamespace(tenant_id=tenant, owner_id=owner, network="test")
    plan = SimpleNamespace(id=uuid4(), subject=str(uuid4()), network="test",
        terms={"action": {"bundle": "pack-v1", "revision_id": str(model.revision_id)}})
    now = datetime.now(UTC)
    session.scalar.side_effect = [None, entry] + [None] * 10
    assigned = await fleet.assign(session, device, target, plan, model.model_dump(mode="json"), now)
    job = fleet.job_snapshot(assigned)
    jobs = {job.id: job}

    def claim(tid, key, updates):
        assert tid == tenant and key == job.id
        before = jobs[key]
        if "certification_evidence" in updates and before.certification_evidence:
            return False, before
        jobs[key] = before.model_copy(update=updates)
        return True, jobs[key]

    store = SimpleNamespace(jobs_for=lambda tid: jobs, catalog_for=lambda tid: {model.model_id: entry},
                            claim_job_result=claim)
    workload = agent_workload(store, device, job)
    assert workload.benchmark["model_revision"] == str(model.revision_id)
    measurement = Measurement(**pins, file_hash=job.file_hash, revision_id=str(model.revision_id),
        runner_version="2", backend=workload.backend, metric=metric, rate=8.0, samples=3,
        passed=True, stub=False)
    payload = dict(measurement=measurement.model_dump(), sample_ms=60000, sustained=True)
    measurement.signature = signer.sign(signed_measurement(job, payload)).hex()
    args = dict(catalog_id=job.catalog_id, image_hash=job.file_hash, image_ref=job.image_ref,
        runtime=job.runtime, prompt_pack=job.suite_id, environment_hash=job.environment_hash,
        certification_job_id=job.id, sustained=True, thermal_c=50, sample_ms=60000,
        decode_tok_s=8.0 if task == "chat" else None, measurement=measurement)
    first = record_scorecard(store, tenant, device, **args)
    assert record_scorecard(store, tenant, device, **args) == first
    result = fleet.record_result(store, device, jobs[job.id], passed=True,
        image_hash=job.file_hash, environment_hash=job.environment_hash)
    assert result.status == "passed"
    session.scalar = Mock(side_effect=[None, SimpleNamespace(lab=False, created_at=now),
                                     SimpleNamespace(lab=True, created_at=now)])
    publish(session, result)
    publish(session, result)
    session.execute.assert_not_called()
    publish(session, result)
    session.execute.assert_called_once()
    assert device.sell_state == "selling"


@pytest.mark.parametrize("backend,target,name", [
    ("rkllm", "radxa-rock-5-itx-plus-16gb", "weights.rkllm"),
    ("rknn", "radxa-rock-5-itx-plus-32gb", "vision.rknn"),
    ("qnn-v68", "radxa-dragon-q8b-16gb", "context.bin"),
    ("ruhmi", "renesas-rz-v2h-16gb", "mera.plan"),
])
def test_compiled_pins(backend, target, name):
    from hypermesh_service.benchmark_matrix import Artifact

    pins = dict(backend=backend, target=target, compiler_version="2.0", runtime_version="2.0",
                soc_id=37 if backend == "qnn-v68" else None, files={name: "sha256:" + "f"*64})
    assert Artifact(**pins).target == target
    for bad in (dict(target="agx-large"), dict(files={name: "unverified"})):
        with pytest.raises(ValueError):
            Artifact(**(pins | bad))
    if backend == "rkllm":
        with pytest.raises(ValueError):
            Artifact(**(pins | {"runtime_version": "1.0"}))


@pytest.mark.asyncio
@pytest.mark.parametrize("lab", [True, False])
async def test_initial_and_deferred_enrollment_leave_fleet_classes_idle(lab):
    from hypermesh_service.benchmark_matrix import FLEET_ONLY
    from hypermesh_service.host_certification import enqueue_host_cert_job, enqueue_host_cert_job_async

    for key in FLEET_ONLY:
        device = SimpleNamespace(class_id=key, lab=lab, required_certification_protocol=None)
        assert enqueue_host_cert_job(None, tenant_id=uuid4(), device=device) is None
        assert await enqueue_host_cert_job_async(None, tenant_id=uuid4(), device=device) is None
