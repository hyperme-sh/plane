"""Contract tests for forum model lease admission across environments."""

from __future__ import annotations

import importlib.util
import inspect
import re
from pathlib import Path

import hypermesh_service
import pytest

PACKAGE_ROOT = Path(hypermesh_service.__file__).resolve().parent
LEGACY_UNIT_TEST = Path(__file__).resolve().parent / "test_forum_test_model_lease.py"


def test_forum_test_model_lease_module_removed():
    spec = importlib.util.find_spec("hypermesh_service.forum_test_model_lease")
    assert spec is None
    assert not (PACKAGE_ROOT / "forum_test_model_lease.py").exists()


def test_forum_test_model_lease_unit_tests_removed():
    assert not LEGACY_UNIT_TEST.exists()


def test_create_lease_route_has_no_test_forum_admission_branch():
    from hypermesh_service.interfaces.api import routes as routes_module

    source = inspect.getsource(routes_module.create_lease)
    assert "forum_test_model_lease" not in source
    assert "forum_test_renter" not in source
    assert "verified_forum_self_use" not in source


def test_offered_lease_has_no_test_forum_admission_switch():
    from hypermesh_service import leases as leases_module

    source = inspect.getsource(leases_module.create_offered_lease)
    assert "verified_forum_self_use" not in source
    assert "Verified TEST forum model self-use required" not in source
    assert "qualified TEST forum artifact" not in source
    assert "s3rch_forum_test_catalog" not in source


@pytest.mark.parametrize(
    "pattern",
    [
        r"HYPERMESH_DEPLOYMENT_TIER.*forum",
        r"forum_test_model",
    ],
)
def test_hypermesh_service_has_no_test_forum_lease_admission_env(pattern: str):
    regex = re.compile(pattern, re.IGNORECASE)
    offenders: list[str] = []
    for path in PACKAGE_ROOT.rglob("*.py"):
        for lineno, line in enumerate(path.read_text().splitlines(), 1):
            if regex.search(line):
                offenders.append(f"{path.relative_to(PACKAGE_ROOT)}:{lineno}:{line.strip()}")
    assert not offenders, "\n".join(offenders)