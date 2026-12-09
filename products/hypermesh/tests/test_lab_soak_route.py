"""POST /lab/soaks auth and process startup.

queue_lab_soak used to call require_owner_or_internal without renter_user_id.
That TypeError is per request. The container entrypoint runs Alembic before
the server. Importing the app must not exit, and a missing static directory
is only a warning.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hypermesh_service.internal_auth import INTERNAL_SETTLE_REQUIRED
from conftest import internal_settle_headers, tenant_session_headers

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _child_env() -> dict[str, str]:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("DATABASE_URL", None)
    return env


def test_hypermesh_app_imports_and_lifespan_starts(app):
    import hypermesh_service.app as app_module
    from hypermesh_service.interfaces.api.routes import queue_lab_soak, router

    assert app_module.create_app is not None
    assert any(getattr(route, "endpoint", None) is queue_lab_soak for route in router.routes)

    with TestClient(app) as client:
        health = client.get("/api/v1/health/")
        assert health.status_code == 200, health.text


def test_missing_static_files_directory_is_a_warning_and_import_exits_zero():
    """A fresh process imports the app. The missing ui/ directory must not exit."""

    script = """
import hypermesh_service.app
import hypermesh_service.interfaces.api.routes as routes
print("IMPORT_OK", routes.queue_lab_soak.__name__)
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=_REPO_ROOT / "products/hypermesh",
        env=_child_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode == 0, combined
    assert "Static files directory not found" in combined
    assert "IMPORT_OK queue_lab_soak" in proc.stdout
    assert "TypeError" not in combined
    assert "renter_user_id" not in combined




def _soak_body() -> dict[str, str]:
    return {
        "class_id": "agx-large",
        "catalog_id": "hf-lab-soak-route",
        "artifact_name": "Lab soak route",
        "file_hash": "sha256:abc",
    }


@pytest.mark.asyncio
async def test_queue_lab_soak_internal_caller_not_500_unauthorized_rejected(
    http_client, tenant_a
):
    body = _soak_body()
    allowed = await http_client.post(
        "/api/v1/hypermesh/lab/soaks",
        headers=internal_settle_headers(tenant_a),
        json=body,
    )
    assert allowed.status_code < 500, allowed.text
    assert allowed.status_code == 201, allowed.text
    queued = allowed.json()
    assert queued["class_id"] == "agx-large"
    assert queued["soak_job_id"]

    denied = await http_client.post(
        "/api/v1/hypermesh/lab/soaks",
        headers={"X-Tenant-ID": str(tenant_a)},
        json=body,
    )
    assert denied.status_code in {401, 403}
    assert denied.status_code == 401
    assert denied.json()["detail"] == INTERNAL_SETTLE_REQUIRED

    # A tenant-session JWT is not an owner of this hop. Do not treat sub as a renter.
    stranger = await http_client.post(
        "/api/v1/hypermesh/lab/soaks",
        headers=tenant_session_headers(tenant_a),
        json=body,
    )
    assert stranger.status_code in {401, 403}
    assert stranger.json()["detail"] == INTERNAL_SETTLE_REQUIRED


@pytest.mark.asyncio
async def test_promote_catalog_internal_caller_not_500_unauthorized_rejected(
    http_client, tenant_a
):
    body = {
        "catalog_id": "upload-route-check",
        "class_id": "agx-large",
        "artifact_name": "upload-route-check",
        "file_hash": "sha256:" + ("ab" * 32),
        "admission_id": str(uuid.uuid4()),
    }
    allowed = await http_client.post(
        "/api/v1/hypermesh/catalog/promote",
        headers=internal_settle_headers(tenant_a),
        json=body,
    )
    assert allowed.status_code < 500, allowed.text
    assert allowed.status_code == 201, allowed.text
    assert allowed.json()["certified"] is False

    denied = await http_client.post(
        "/api/v1/hypermesh/catalog/promote",
        headers={"X-Tenant-ID": str(tenant_a)},
        json=body,
    )
    assert denied.status_code in {401, 403}
    assert denied.json()["detail"] == INTERNAL_SETTLE_REQUIRED




def test_entrypoint_verifies_owner_bundle_before_app_import():
    entrypoint = (_REPO_ROOT / "products/hypermesh/docker-entrypoint.sh").read_text()
    assert "set -eu" in entrypoint
    assert entrypoint.index("python -m hypermesh_service.schema_startup") < entrypoint.index('exec "$@"')
