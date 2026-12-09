"""AGX preflight pins. No live Jetson in this environment."""

from __future__ import annotations

from pathlib import Path

from hypermesh_service.agx_preflight import (
    CUDA,
    CUDA_RESCUE,
    L4T,
    collect_facts,
    evaluate,
)


def _ready() -> dict:
    return {
        "device_tree_model": "NVIDIA Jetson AGX Orin Developer Kit",
        "memory_total_bytes": 61 * (1 << 30),
        "arch": "aarch64",
        "kernel": "6.8.12-tegra",
        "l4t": L4T,
        "ubuntu": "24.04.5",
        "cuda": CUDA,
        "default_target": "multi-user.target",
        "packages": {"gdm3": True, "nvidia-l4t-3d-core": True},
        "boot_control": True,
        "nvpmodel_id": 2,
        "power_mode": "30W",
        "jetson_clocks_present": True,
        "jetson_clocks": False,
        "tegrastats": True,
        "docker": True,
        "nvidia_runtime": True,
        "wireguard_tools": True,
        "llama_bench": False,
    }


def test_ready_fixture_passes_without_tensorrt_or_native_bench() -> None:
    report = evaluate(_ready())
    assert report["ok"] is True
    by_name = {item["name"]: item for item in report["checks"]}
    assert by_name["tensorrt"]["ok"] is True
    assert "not required" in by_name["tensorrt"]["detail"]
    assert by_name["llama_bench"]["ok"] is True
    assert by_name["jetson_clocks"]["ok"] is True


def test_wrong_l4t_cuda_rescue_and_graphical_target_fail_closed() -> None:
    facts = _ready()
    facts["l4t"] = "R36.4.3"
    facts["cuda"] = CUDA_RESCUE
    facts["default_target"] = "graphical.target"
    facts["ubuntu"] = "22.04"
    facts["kernel"] = "5.15.0"
    report = evaluate(facts)
    assert report["ok"] is False
    failed = {item["name"] for item in report["checks"] if not item["ok"]}
    assert {"l4t", "cuda", "headless", "ubuntu", "kernel"} <= failed
    cuda = next(item for item in report["checks"] if item["name"] == "cuda")
    assert "rescue" in cuda["detail"]


def test_running_clocks_and_missing_jetson_clocks_fail() -> None:
    running = _ready()
    running["jetson_clocks"] = True
    assert evaluate(running)["ok"] is False
    missing = _ready()
    missing["jetson_clocks_present"] = False
    missing["jetson_clocks"] = None
    report = evaluate(missing)
    assert report["ok"] is False
    clocks = next(item for item in report["checks"] if item["name"] == "jetson_clocks")
    assert clocks["ok"] is False
    unmeasured = _ready()
    unmeasured["jetson_clocks"] = None
    assert evaluate(unmeasured)["ok"] is False


def test_this_process_is_not_treated_as_a_ready_agx() -> None:
    if Path("/etc/nv_tegra_release").is_file():
        return
    report = evaluate(collect_facts())
    assert report["ok"] is False
    assert any(item["name"] == "l4t" and item["ok"] is False for item in report["checks"])


def test_class_match_rejects_other_modules_and_insufficient_or_unknown_memory():
    for changes in (
        {"device_tree_model": "NVIDIA Jetson Orin NX"},
        {"device_tree_model": None},
        {"memory_total_bytes": 32 * (1 << 30)},
        {"memory_total_bytes": None},
    ):
        assert evaluate({**_ready(), **changes})["ok"] is False


def test_collect_reads_hardware_model_and_memory_from_the_target():
    files = {
        "/proc/device-tree/model": "NVIDIA Jetson AGX Orin Developer Kit\x00",
        "/proc/meminfo": "MemTotal:       63963136 kB\nMemAvailable: 100000 kB",
    }
    facts = collect_facts(
        read_text=files.get, run=lambda args: (127, "", ""),
        which=lambda name: None, uname=lambda: ("aarch64", "6.8.12-tegra"),
    )
    assert facts["device_tree_model"] == "NVIDIA Jetson AGX Orin Developer Kit"
    assert facts["memory_total_bytes"] == 63963136 * 1024
