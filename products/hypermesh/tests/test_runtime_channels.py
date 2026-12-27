"""Runtime tag policy and admission storage/peer contracts."""
import hashlib
import json
from pathlib import Path
import uuid

import pytest
from pydantic import ValidationError
from hypermesh_service import service_channels
from hypermesh_service.private_models.admission_contracts import (
    AdmissionTarget, SandboxEvidence, authority_payload, authority_target_hash, canonical_hash,
)

VECTORS = json.loads(Path(__file__).with_name('service-reference-vectors.json').read_text())
REPOSITORY = VECTORS['repository']


@pytest.fixture(autouse=True)
def repository_policy(monkeypatch):
    monkeypatch.setenv('HYPERMESH_RUNTIME_IMAGE_REPOSITORIES', json.dumps([REPOSITORY]))


def target(**images):
    config = {'context_tokens': 4096, 'jinja': False, 'timeout_seconds': 120}
    return dict(revision_id=uuid.uuid4(), format='gguf', owner_sub='owner', class_id='agx-large',
                backend='cuda-jetson', runtime='nvidia', configuration=config,
                configuration_sha256=canonical_hash(config), manifest_sha256='a'*64,
                inspection_sha256='b'*64, file_sha256='c'*64, size_bytes=10, license='MIT', **images)


@pytest.mark.parametrize('image', VECTORS['accepted'])
def test_admission_stores_canonical_tag_and_preserves_authority_hash(image):
    model = AdmissionTarget.model_validate(target(runtime_image=image))
    local = model.model_dump(mode="json")
    peer = model.model_dump(mode="json", by_alias=True)
    assert local["runtime_image"] == peer["runtime_image_ref"] == image
    assert "runtime_image_digest" not in local
    assert authority_payload(local) == peer
    historical = dict(peer)
    historical["runtime_image_digest"] = historical.pop("runtime_image_ref")
    assert authority_target_hash(local) == canonical_hash(historical)


@pytest.mark.parametrize('image', VECTORS['rejected'])
def test_new_reference_reuses_shared_refusals(image):
    with pytest.raises(ValueError):
        service_channels.reference(image, REPOSITORY)
    with pytest.raises(ValidationError):
        AdmissionTarget.model_validate(target(runtime_image=image))


def test_unapproved_channel_is_refused():
    with pytest.raises(ValidationError):
        AdmissionTarget.model_validate(target(runtime_image='foreign.test/runtime:test'))


def test_legacy_admission_field_is_refused():
    for images in (
        {},
        {"runtime_image_digest": REPOSITORY + ":test"},
        {"runtime_image": REPOSITORY + ":test", "runtime_image_digest": REPOSITORY + ":test"},
    ):
        with pytest.raises(ValidationError):
            AdmissionTarget.model_validate(target(**images))


def test_deployment_policy_adds_a_repository_alongside_the_seed():
    from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME, runtime_image

    assert runtime_image(SEEDED_LLAMA_RUNTIME) == "ghcr.io/hyperme-sh/llama-runtime:latest"
    assert runtime_image(REPOSITORY + ":test") == REPOSITORY + ":test"
    with pytest.raises(ValueError):
        runtime_image("registry.example/fixture/runtime:test")


@pytest.mark.parametrize("policy", [None, "", "   ", "[]"])
def test_agent_runtime_approves_only_the_seeded_repository_without_extras(monkeypatch, policy):
    from hypermesh_service.domain.models import AgentJob
    from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME

    name = "HYPERMESH_RUNTIME_IMAGE_REPOSITORIES"
    if policy is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, policy)
    job = {"job_id": uuid.uuid4(), "device_id": uuid.uuid4(), "kind": "lease_start"}
    assert AgentJob(**job, image_ref=SEEDED_LLAMA_RUNTIME).image_ref == SEEDED_LLAMA_RUNTIME
    with pytest.raises(ValidationError, match="approved repository"):
        AgentJob(**job, image_ref=REPOSITORY + ":test")


def test_sandbox_report_selects_only_an_approved_tag():
    report = dict(target_sha256='a'*64, lab_job_id=uuid.uuid4(), lab_device_id=uuid.uuid4(),
                  observed_class_id='agx-large', file_sha256='b'*64, backend='cuda-jetson',
                  configuration_sha256='c'*64, soak_passed=True, egress_ok=True, egress_reason='isolated')
    model = SandboxEvidence.model_validate(dict(report, runtime_image=REPOSITORY + ":test"))
    assert model.model_dump()["runtime_image"] == REPOSITORY + ":test"
    with pytest.raises(ValidationError):
        SandboxEvidence.model_validate(dict(report, runtime_image=REPOSITORY + "@sha256:" + "d" * 64))


def test_shared_source_binding():
    source = json.loads(Path(__file__).with_name('service-channels-source.json').read_text())
    for path in (Path(service_channels.__file__), Path(__file__).with_name('service-reference-vectors.json')):
        assert hashlib.sha256(path.read_bytes()).hexdigest() == source['sha256'][path.name]


@pytest.mark.parametrize('policy', ['not-json', '{}', '[null]', '["bad"]',
    '["'+REPOSITORY+'", "bad"]', '["'+REPOSITORY+'", "'+REPOSITORY+'"]'])
def test_invalid_repository_policy_fails_closed(monkeypatch, policy):
    from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME

    monkeypatch.setenv('HYPERMESH_RUNTIME_IMAGE_REPOSITORIES', policy)
    for image in (SEEDED_LLAMA_RUNTIME, REPOSITORY + ':test'):
        with pytest.raises(ValidationError):
            AdmissionTarget.model_validate(target(runtime_image=image))


@pytest.mark.parametrize("profile_field", ["runtime_image", "image_ref"])
def test_profile_and_dispatch_shapes(profile_field):
    from hypermesh_service.private_models.runtime_profiles import RuntimeProfile
    from hypermesh_service.domain.models import AgentJob
    image = REPOSITORY + ':test'
    profile = RuntimeProfile.model_validate(dict(id='runtime', class_id='agx-large',
        architectures=['llama'], configuration=target()['configuration'], **{profile_field: image}))
    assert profile.image_ref == image
    job = AgentJob.model_validate(dict(job_id=uuid.uuid4(), device_id=uuid.uuid4(),
        kind='compact_cert', file_hash='sha256:'+'a'*64, image_ref=image))
    assert job.model_dump()["image_ref"] == image
    assert "image_digest" not in job.model_dump()
    assert job.file_hash == 'sha256:'+'a'*64


def test_lab_pull_model_hash_is_not_a_runtime_channel():
    from hypermesh_service.domain.models import AgentJob
    pin = "sha256:" + "b" * 64
    job = AgentJob(job_id=uuid.uuid4(), device_id=uuid.uuid4(), kind="lab_pull", file_hash=pin)
    assert job.file_hash == pin
    assert job.image_ref is None
    with pytest.raises(ValidationError):
        AgentJob(job_id=job.job_id, device_id=job.device_id, kind="lab_pull", image_ref=pin)


@pytest.mark.parametrize("old_key", ["image_digest", "runtime_image"])
def test_agent_wire_never_selects_an_obsolete_runtime_field(old_key):
    from hypermesh_service.domain.models import AgentJob

    job = AgentJob.model_validate({
        "job_id": uuid.uuid4(), "device_id": uuid.uuid4(), "kind": "lease_start",
        old_key: REPOSITORY + ":test",
    })
    assert job.image_ref is None


@pytest.mark.parametrize('image', [
    REPOSITORY + '@sha256:' + 'b' * 64,
    'sha256:' + 'b' * 64,
    'runtime:latest',
])
def test_agent_runtime_requires_an_approved_repository_and_tag(image):
    from hypermesh_service.domain.models import AgentJob
    with pytest.raises(ValidationError):
        AgentJob(job_id=uuid.uuid4(), device_id=uuid.uuid4(), kind='lease_start',
                 image_ref=image)


@pytest.mark.parametrize('certified', [False, True])
def test_channel_catalog_visibility_keeps_certification_gate(certified):
    from hypermesh_service.catalog_pack import catalog_is_public
    assert catalog_is_public('channel-row', certified=certified,
        image_ref=REPOSITORY+':test') is certified
    assert not catalog_is_public('channel-row', certified=certified,
        image_ref='foreign.example/model:test')
