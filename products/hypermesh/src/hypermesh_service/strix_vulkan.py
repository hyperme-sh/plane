"""The managed Strix fleet's class and certification workload contract."""
import os
import re

from fastapi import HTTPException

from hypermesh_service.domain.models import placement_blocked

VULKAN_PROTOCOL = "vulkan-llama-bench-depth-v1"
HALO_CLASSES = {
    "halo395-1": "amd-ryzen-ai-max-395",
    "halo495-1": "amd-ryzen-ai-max-495",
}
HALO_TEST_CLASS = "amd-halo-vulkan-lab"
VULKAN_HARDWARE_CLASSES = frozenset(HALO_CLASSES.values())
VULKAN_CLASSES = VULKAN_HARDWARE_CLASSES | {HALO_TEST_CLASS}


def require_halo_class(serial: str, class_id: str) -> None:
    if serial.startswith("managed-fleet:"):
        alias = serial.removeprefix("managed-fleet:").removeprefix("shared:")
        expected = HALO_CLASSES.get(alias)
        if expected is not None:
            if class_id == HALO_TEST_CLASS and os.environ.get("HYPERMESH_DEPLOYMENT_TIER") == "test":
                return
            if expected == class_id:
                return
            raise HTTPException(409, "Strix Halo class must match the dedicated managed host alias")
    if class_id not in VULKAN_CLASSES:
        return
    raise HTTPException(409, "Strix Halo class must match the dedicated managed host alias")


def require_legacy_cert_dispatch(class_id: str) -> None:
    if class_id in VULKAN_HARDWARE_CLASSES:
        raise HTTPException(409, "Strix Halo certification requires a native Vulkan assignment")


def native_halo_alias(device) -> str:
    # The native endpoint has already authenticated the completed owner
    # registration. These installs use an installation serial, not a fleet serial.
    if device.class_id == HALO_TEST_CLASS:
        from hypermesh_service.experimental_classes import require_experimental_admission

        require_experimental_admission(device.class_id)
        if device.serial.startswith("installation:"):
            alias = device.host_name.casefold()
            if alias in HALO_CLASSES:
                return alias
    require_halo_class(device.serial, device.class_id)
    return device.serial.removeprefix("managed-fleet:").removeprefix("shared:")


def dispatch_pins(device, entry, program, policy, *, reboot_recovery=False, bronze_benchmark=False) -> dict:
    """Freeze native workload pins without emitting a legacy container job."""
    from hypermesh_service.onboarding_certification import source_ok

    alias = native_halo_alias(device)
    if (device.class_id not in VULKAN_CLASSES or not device.enrolled
            or device.archived_at is not None or placement_blocked(device)
            or (device.sell_state not in ("paused", "n/a")
                and not (reboot_recovery and getattr(device, "reboot_required", False))
                and not (bronze_benchmark and device.sell_state == "selling" and device.path_b_state != "green"))
            or device.loaded_instance_state != "none"
            or device.loaded_catalog_id
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", device.observed_environment_hash or "")
            or device.environment_changed_at is None):
        raise HTTPException(409, "Vulkan dispatch requires an enrolled, idle and paused or unadvertised Halo")
    suite = program.get("suite_id")
    runtime = policy.get("runtime_sha256")
    collector = policy.get("collector_commit")
    if (entry is None or entry.catalog_id != program.get("catalog_id")
            or not isinstance(suite, str) or not suite.strip()
            or entry.class_id != device.class_id or entry.runtime != VULKAN_PROTOCOL
            or entry.format != "gguf" or entry.image_ref is not None
            or not source_ok(entry.onboarding_source_ref)
            or type(entry.size_bytes) is not int or not 0 < entry.size_bytes <= 512 * 2**30
            or entry.file_hash != program.get("file_hash")
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", entry.file_hash or "")
            or entry.advertised_context != program.get("context_tokens")
            or type(entry.advertised_context) is not int or not 512 <= entry.advertised_context <= 131072
            or not isinstance(runtime, str) or not re.fullmatch(r"[a-f0-9]{64}", runtime)
            or not isinstance(collector, str) or not re.fullmatch(r"[a-f0-9]{40}", collector)):
        raise HTTPException(409, "Configure matching reviewed Vulkan artifact, workload and collector pins")
    return {
        "measurement_protocol": VULKAN_PROTOCOL, "class_id": device.class_id,
        "hardware_class_id": HALO_CLASSES[alias],
        "os": "linux", "arch": "amd64", "device": "Vulkan0", "samples": 3,
        "generated_tokens": 32, "catalog_id": program["catalog_id"],
        "suite_id": suite, "file_hash": entry.file_hash,
        "context_tokens": entry.advertised_context, "size_bytes": entry.size_bytes,
        "source_ref": entry.onboarding_source_ref, "runtime_sha256": runtime,
        "collector_commit": collector,
        "environment_hash": device.observed_environment_hash,
        "inventory_epoch": device.environment_changed_at.isoformat(), "physical_acceptance": False,
    }
