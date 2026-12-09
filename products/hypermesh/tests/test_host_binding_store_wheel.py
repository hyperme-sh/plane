"""Hypermesh persistence contract installs without any service application."""
import os
from pathlib import Path
import subprocess


def wheel_run(package, code):
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("UV_NO_SYNC", None)
    env.pop("UV_PROJECT_ENVIRONMENT", None)
    subprocess.run(["uv", "run", "--isolated", "--no-editable", "--frozen", "--no-dev",
                    "--refresh-package", package, "--package", package, "python", "-c", code],
                   cwd=Path(__file__).resolve().parents[3], env=env, check=True,
                   text=True)


def test_host_binding_owner_wheel_has_no_application_dependencies():
    wheel_run("host-binding-store", """
import importlib.util
from host_binding_store import bind_organization, lock_identity, organization_id
for name in ('hypermesh_service', 'auth_service', 'controlplane_db', 'api', 'fastapi'):
    assert importlib.util.find_spec(name) is None
""")
