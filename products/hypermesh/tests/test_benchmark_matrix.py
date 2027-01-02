from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hypermesh_service.benchmark_matrix import BACKEND, Measurement, qualifies, signed_measurement
from hypermesh_service.fleet_management import ModelRevision


def check_automatic_report(job, sample):
    """Managed fleet samples are stored on the assignment, even without a pair row."""
    from hypermesh_service import startup_capacity as capacity

    binding = dict(job.lab_binding, automatic=True, fleet_plan_id="plan", hardware_shape_signature="shape")
    current = SimpleNamespace(**(vars(job) | dict(lab_binding=binding, certification_evidence=sample,
                              status=SimpleNamespace(value="passed"), image_hash=job.file_hash)))
    device = SimpleNamespace(id=job.device_id, class_id=binding["class_id"],
                             observed_environment_hash=job.environment_hash, hardware_shape_signature="shape")
    entry = SimpleNamespace(benchmark_revision=binding["model_revision"], class_id=device.class_id,
                            runtime=job.runtime, image_ref=job.image_ref, file_hash=job.file_hash)
    store = SimpleNamespace(jobs_for=lambda _: {job.id: current}, catalog_for=lambda _: {job.catalog_id: entry})
    assert capacity.latest_automatic_job(store, device) is current
    assert capacity.fleet_scorecard(store, device, current) == "accepted"
    current.image_hash = "old"
    assert capacity.fleet_scorecard(store, device, current) == "stale"
    current.image_hash = job.file_hash
    current.id = uuid4()
    assert capacity.fleet_scorecard(store, device, current) == "unknown"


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
    check_automatic_report(job, evidence)
    assert not qualifies(job, {**evidence, "sample_ms": 120000})
    assert not qualifies(SimpleNamespace(**(vars(job) | {"id": uuid4()})), evidence)
    for change in (dict(stub=True), dict(passed=False), dict(backend="other"),
                   dict(file_hash="sha256:"+"b"*64), dict(runtime_sha256="c"*64)):
        changed = {**evidence, "measurement": {**data.model_dump(), **change}}
        changed["measurement"]["signature"] = signer.sign(signed_measurement(job, changed)).hex()
        assert not qualifies(job, changed)
    assert not qualifies(job, {**evidence, "sustained": False})
    if runtime in ("nvidia", "metal", "vulkan"):
        approval.pop("runtime_sha256")
        if runtime == "metal":
            monkeypatch.delenv("HYPERMESH_NATIVE_METAL_POLICY")
            approval["runner_version"] = "host-fleet-metal-decode-v1"
        if runtime == "vulkan":
            job.image_ref += "-vulkan"
        for build in ("a", "c"):
            changed = {**evidence, "measurement": {**data.model_dump(), "runtime_sha256": build * 64}}
            changed["measurement"].update(runner_version=approval["runner_version"], collector_commit=build * 40)
            changed["measurement"]["signature"] = signer.sign(signed_measurement(job, changed)).hex()
            assert qualifies(job, changed)


@pytest.mark.asyncio
@pytest.mark.parametrize("hardware,runtime,task,metric", [
    ("agx-large", "nvidia", "chat", "tokens_per_second"),
    ("amd-ryzen-ai-max-395", "vulkan", "vision", "frames_per_second"),
    ("amd-ryzen-ai-max-495", "rocm", "embedding", "embeddings_per_second"),
    ("apple-silicon", "metal", "chat", "tokens_per_second"),
    ("radxa-orion-o6n", "cpu", "speech", "audio_seconds_per_second"),
])
@pytest.mark.parametrize("channel", [False, True])
async def test_revision_dispatch_and_evidence(monkeypatch, hardware, runtime, task, metric, channel):
    from datetime import UTC, datetime
    import json
    from unittest.mock import AsyncMock, Mock
    from hypermesh_service import fleet_benchmarks as fleet
    from hypermesh_service.benchmark_matrix import draft, publish
    from hypermesh_service.cert_workload import agent_workload
    from hypermesh_service.scorecard import record_agent_scorecard
    from threading import get_ident

    pins = dict(runtime_sha256="b"*64, collector_commit="c"*40)
    monkeypatch.setenv("HYPERMESH_NATIVE_METAL_POLICY", json.dumps(pins))
    signer = Ed25519PrivateKey.generate()
    policy = dict(verifier_public_key=signer.public_key().public_bytes_raw().hex(), runtime_sha256=pins["runtime_sha256"], runner_version="2", task=task,
                  min_sample_ms=30000, min_rate=2.0)
    if channel and runtime == "metal":
        policy.pop("runtime_sha256")
        policy["runner_version"] = "host-fleet-metal-decode-v1"
        monkeypatch.delenv("HYPERMESH_NATIVE_METAL_POLICY")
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

    loop_thread = get_ident()

    def claim(tid, key, updates):
        assert get_ident() != loop_thread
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
        runner_version=policy["runner_version"], backend=workload.backend, metric=metric, rate=8.0, samples=3,
        passed=True, stub=False)
    payload = dict(measurement=measurement.model_dump(), sample_ms=60000, sustained=True)
    measurement.signature = signer.sign(signed_measurement(job, payload)).hex()
    args = dict(catalog_id=job.catalog_id, image_hash=job.file_hash, image_ref=job.image_ref,
        runtime=job.runtime, prompt_pack=job.suite_id, environment_hash=job.environment_hash,
        certification_job_id=job.id, sustained=True, thermal_c=50, sample_ms=60000,
        decode_tok_s=8.0 if task == "chat" else None, measurement=measurement)
    first = await record_agent_scorecard(job, store, tenant, device, **args)
    assert await record_agent_scorecard(job, store, tenant, device, **args) == first
    result = await fleet.record_result(store, device, jobs[job.id], passed=True,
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
    if runtime == "metal":
        from hypermesh_service.catalog_pack import visible_catalog_row
        values = session.execute.call_args.args[0].compile().params
        entry.benchmark_envelope = values["benchmark_envelope"]
        assert not visible_catalog_row(entry)
        entry.certified = True
        assert visible_catalog_row(entry)
        entry.benchmark_envelope["runtime_sha256"] = "e"*64
        assert visible_catalog_row(entry) is channel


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


@pytest.mark.parametrize("algorithm", ["Ed25519", "ES384"])
def test_verifier_algorithms(algorithm, monkeypatch):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, utils
    from hypermesh_service.benchmark_matrix import Approval, verified

    def keys():
        if algorithm == "Ed25519":
            key = Ed25519PrivateKey.generate()
            return key, key.public_key().public_bytes_raw().hex()
        key = ec.generate_private_key(ec.SECP384R1())
        return key, key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint).hex()

    key, public = keys()
    policy = dict(algorithm=algorithm, verifier_public_key=public, runtime_sha256="a"*64,
                  runner_version="1", task="chat", min_sample_ms=100, min_rate=1)
    Approval(**policy)
    job = SimpleNamespace(id=uuid4(), tenant_id=uuid4(), device_id=uuid4(), environment_hash="env",
                          catalog_id="model", suite_id="thin-v1", runtime="nvidia", image_ref="image",
                          lab_binding={"class_id": "thor"})
    sample = Measurement(file_hash="sha256:"+"f"*64, revision_id=str(uuid4()),
                         runner_version="1", runtime_sha256="a"*64, backend="cuda-jetson",
                         metric="tokens_per_second", rate=2.0, samples=2, passed=True, stub=False)
    body = dict(sample_ms=100, sustained=True, measurement=sample.model_dump())
    message = signed_measurement(job, body)
    assert b'"algorithm"' not in message
    if algorithm == "Ed25519":
        signature = key.sign(message)
    else:
        r, s = utils.decode_dss_signature(key.sign(message, ec.ECDSA(hashes.SHA384())))
        signature = r.to_bytes(48, "big") + s.to_bytes(48, "big")
    body["measurement"]["signature"] = signature.hex()
    assert verified(job, body, policy)
    assert not verified(job, body | {"sample_ms": 101}, policy)
    assert not verified(job, body, policy | {"verifier_public_key": keys()[1]})
    other = "ES384" if algorithm == "Ed25519" else "Ed25519"
    for tag in (other, "unknown"):
        assert not verified(job, body, policy | {"algorithm": tag})
        with pytest.raises(ValueError):
            Approval(**(policy | {"algorithm": tag}))
    for invalid in (None, "", "bad", "0"*128, "1"*192):
        assert not verified(job, body | {"measurement": body["measurement"] | {"signature": invalid}}, policy)
    monkeypatch.setenv(f"PLANE_FLEET_{algorithm.upper()}_PUBLIC_KEY", keys()[1])
    with pytest.raises(ValueError):
        Approval(**policy)


async def test_verifier_checks_machine_digest(monkeypatch):
    from unittest.mock import AsyncMock
    from fastapi import HTTPException
    from hypermesh_service import machine_identity, verifier_assignment
    session = AsyncMock()
    session.scalar.return_value = None
    body = SimpleNamespace(tenant_id=uuid4(), machine_digest="a"*64)
    device = SimpleNamespace(id=uuid4())
    monkeypatch.setattr(machine_identity, "legacy_snapshot", AsyncMock())
    allowed = AsyncMock(return_value=False)
    monkeypatch.setattr(machine_identity, "access_allowed", allowed)
    with pytest.raises(HTTPException):
        await verifier_assignment.authenticate_machine(session, body, device)
    allowed.assert_awaited_once_with(body.tenant_id, device.id, device.id, body.machine_digest)
