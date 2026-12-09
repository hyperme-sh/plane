"""Packaging and repository contract tests for Plane."""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HYPERMESH = ROOT / "products" / "hypermesh"


def test_packaging_has_no_vendored_controlplane_accounting():
    assert not (ROOT / "packages" / "controlplane-accounting").exists()
    hypermesh_toml = (HYPERMESH / "pyproject.toml").read_text()
    assert "controlplane-accounting @ git+https://github.com/hyperme-sh/controlplane-accounting.git@v0.6.0" in hypermesh_toml


def test_packaging_has_no_legacy_auth_bridge_dependency():
    hypermesh_toml = (HYPERMESH / "pyproject.toml").read_text()
    assert "controlplane-legacy-auth-bridge" not in hypermesh_toml


def test_plane_dependency_graph_has_no_owner_service_repository_code():
    locked = tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    assert {"operator-ban-store", "auth-service", "user-service"}.isdisjoint(
        package["name"] for package in locked
    )
    for package in locked:
        source = package["source"].get("git", "")
        assert "/auth-service.git" not in source
        assert "/user-service.git" not in source


def test_no_hmac_ticket_settings_in_selfhost():
    assert "HYPERMESH_TICKET_HMAC" not in (ROOT / "selfhost/compose.yaml").read_text()


def test_git_grep_has_no_hmac_ticket_references():
    proc = subprocess.run(
        [
            "git", "grep", "-i", "TICKET_HMAC", "--",
            "products/hypermesh/src",
            ":(exclude)products/hypermesh/tests/test_lease_ticket.py",
            "products/hypermesh/README.md",
            "selfhost",
            ":(glob)scripts/*.py",
        ],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert proc.returncode == 1, proc.stdout
