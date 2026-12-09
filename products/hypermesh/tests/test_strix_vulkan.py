from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from hypermesh_service.strix_vulkan import HALO_CLASSES, VULKAN_PROTOCOL, dispatch_pins, require_halo_class


@pytest.mark.parametrize("alias,class_id", HALO_CLASSES.items())
@pytest.mark.parametrize("sell_state", ["paused", "n/a"])
def test_halo_enrollment_and_dispatch_use_exact_class(alias, class_id, sell_state):
    now = datetime.now(UTC)
    device = SimpleNamespace(
        serial=f"managed-fleet:{alias}", class_id=class_id, enrolled=True, archived_at=None, sell_state=sell_state, loaded_instance_state="none", loaded_catalog_id=None,
        observed_environment_hash="sha256:" + "e" * 64, environment_changed_at=now,
    )
    entry = SimpleNamespace(
        catalog_id="halo-model", class_id=class_id, runtime=VULKAN_PROTOCOL, format="gguf", image_ref=None,
        size_bytes=12345, file_hash="sha256:" + "f" * 64, advertised_context=16384,
        onboarding_source_ref="bartowski/model@" + "a" * 40 + "/model.gguf",
    )
    program = dict(catalog_id=entry.catalog_id, suite_id="pack-v1",
                   file_hash=entry.file_hash, context_tokens=entry.advertised_context)
    policy = dict(runtime_sha256="b" * 64, collector_commit="c" * 40)
    pins = dispatch_pins(device, entry, program, policy)
    assert pins["device"] == "Vulkan0" and pins["inventory_epoch"] == now.isoformat()
    assert pins["hardware_class_id"] == class_id
    assert pins["measurement_protocol"] == VULKAN_PROTOCOL and "image_digest" not in pins
    with pytest.raises(HTTPException, match="matching reviewed Vulkan"):
        dispatch_pins(device, entry, {**program, "suite_id": None}, policy)
    with pytest.raises(HTTPException, match="matching reviewed Vulkan"):
        dispatch_pins(device, entry, program, {**policy, "runtime_sha256": None})
    if alias == "halo395-1":
        other = "amd-ryzen-ai-max-495"
    else:
        other = "amd-ryzen-ai-max-395"
    with pytest.raises(HTTPException, match="must match"):
        require_halo_class(device.serial, other)
    require_halo_class(f"managed-fleet:shared:{alias}", class_id)
    with pytest.raises(HTTPException, match="must match"):
        require_halo_class(f"managed-fleet:shared:{alias}", other)
    device.sell_state = "selling"
    with pytest.raises(HTTPException, match="idle and paused"):
        dispatch_pins(device, entry, program, policy)


@pytest.mark.parametrize("class_id", HALO_CLASSES.values())
def test_halo_does_not_queue_or_dispatch_legacy_jobs(class_id):
    from hypermesh_service.cert_workload import agent_workload
    from hypermesh_service.domain.models import JobKind
    from hypermesh_service.host_certification import enqueue_compact_cert_job, enqueue_lab_envelope_job

    device = SimpleNamespace(id="device", tenant_id="tenant", class_id=class_id)
    for queue in (enqueue_compact_cert_job, enqueue_lab_envelope_job):
        with pytest.raises(HTTPException, match="requires a native Vulkan assignment"):
            queue(None, tenant_id=device.tenant_id, device=device)
    for kind in (JobKind.PATH_B, JobKind.COMPACT_CERT):
        job = SimpleNamespace(tenant_id=device.tenant_id, device_id=device.id, kind=kind)
        with pytest.raises(HTTPException, match="requires a native Vulkan assignment"):
            agent_workload(None, device, job)


def test_shared_trial_class_is_restricted_to_test_managed_halos(monkeypatch):
    from hypermesh_service.strix_vulkan import HALO_TEST_CLASS

    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    for alias in HALO_CLASSES:
        require_halo_class(f"managed-fleet:shared:{alias}", HALO_TEST_CLASS)
    with pytest.raises(HTTPException, match="must match"):
        require_halo_class("managed-fleet:shared:agx64-1", HALO_TEST_CLASS)

    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "production")
    with pytest.raises(HTTPException, match="must match"):
        require_halo_class("managed-fleet:shared:halo395-1", HALO_TEST_CLASS)
