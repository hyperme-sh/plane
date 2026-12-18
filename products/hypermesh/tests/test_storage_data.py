import base64
from unittest.mock import MagicMock
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from hypermesh_service import storage_data as module


@pytest.fixture
def fixture(monkeypatch):
    app = FastAPI()
    app.include_router(module.router)
    app.state.hm_persist = MagicMock()
    tenant = uuid4()
    db = app.state.hm_persist.engine.begin.return_value.__enter__.return_value
    db.scalar.return_value = tenant
    for role in ("ADMIN", "DEPLOY", "READ"):
        monkeypatch.setenv(f"PLANE_STORAGE_{role}_TOKEN", role)
    with TestClient(app) as client:
        yield client, f"/hypermesh/internal/storage/{tenant}/providers", db, tenant


def desired():
    key = base64.b64encode(b"a" * 64).decode()
    return {"provider": "azure_blob", "is_enabled": True, "region": "",
            "azure_connection_string": f"DefaultEndpointsProtocol=https;AccountName=example;AccountKey={key};EndpointSuffix=core.windows.net",
            "azure_container_name": "objects"}


def test_provider_roles_and_redaction(fixture):
    client, path, db, tenant = fixture
    assert client.get(path).status_code == 403
    client.headers["Authorization"] = "Bearer ADMIN"
    assert client.get(path + "?active=true").status_code == 403
    assert client.post(path + "/deploy", json=desired()).status_code == 403
    invalid = client.post(path + "/configure", json={"azure_connection_string": "never-echo"})
    assert invalid.status_code == 422 and "never-echo" not in invalid.text
    db.execute.assert_not_called()
    db.execute.return_value.mappings.return_value = [
        dict(module.Provider(**desired()).model_dump(), tenant_id=tenant)
    ]
    response = client.get(path)
    assert response.json()[0]["azure_connection_string"] == "****"
    assert response.headers["cache-control"] == "no-store"
    client.headers["Authorization"] = "Bearer READ"
    assert client.get(path).status_code == 403
    assert client.get(path + "?active=true").json()[0]["azure_connection_string"] == desired()["azure_connection_string"]


def test_deploy_is_idempotent_and_cannot_replace_admin(fixture):
    client, path, db, tenant = fixture
    client.headers["Authorization"] = "Bearer DEPLOY"
    rows = db.execute.return_value.mappings.return_value.all
    rows.return_value = []
    response = client.post(path + "/deploy", json=desired())
    assert response.json()["changed"]
    assert any("FOR UPDATE" in str(call.args[0]) for call in db.execute.call_args_list)
    assert any("INSERT INTO operator_audit" in str(call.args[0]) for call in db.execute.call_args_list)
    current = dict(module.Provider(**desired()).model_dump(), id=uuid4(), tenant_id=tenant)
    rows.return_value = [current]
    assert not client.post(path + "/deploy", json=desired()).json()["changed"]
    current["updated_by_user_id"] = "admin"
    assert client.post(path + "/deploy", json=desired()).status_code == 409


def test_rotation_preserves_namespace_and_previous_digest(fixture):
    _, _, _, tenant = fixture
    current = dict(module.Provider(**desired()).model_dump(), tenant_id=str(tenant))
    rotated = dict(current, azure_connection_string=current["azure_connection_string"].replace(
        base64.b64encode(b"a" * 64).decode(), base64.b64encode(b"b" * 64).decode()))
    digest = module.fingerprint(current)
    assert module.decide([current], rotated, digest) == "update"
    with pytest.raises(ValueError):
        module.decide([current], rotated, None)
    with pytest.raises(ValueError):
        module.decide([current], dict(rotated, azure_container_name="other"), digest)
