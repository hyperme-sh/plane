"""Upload declarations and source capability limits, without live Azure."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from controlplane_identity.security.tenant_session_jwt import (
    mint_host_setup_session,
    mint_tenant_session_jwt,
)
from fastapi import HTTPException
from hypermesh_service.private_models.contracts import (
    MAX_REVISION_BYTES,
    RevisionCreate,
)
from hypermesh_service.private_models.routes import principal, require_uploading
from hypermesh_service.private_models.storage import (
    AzureQuarantineStorage,
    UploadPolicy,
    blob_path,
    upload_policy,
)
from pydantic import ValidationError
from starlette.requests import Request


def manifest(size=10):
    return {
        "request_id": str(uuid.uuid4()),
        "name": "Private model",
        "license": "mit",
        "files": [{"name": "weights.gguf", "size_bytes": size, "sha256": "a" * 64}],
    }


@pytest.mark.parametrize(
    "change",
    [
        {"files": []},
        {"files": [{"name": "../model.gguf", "size_bytes": 1, "sha256": "a" * 64}]},
        {"files": [{"name": "model.pkl", "size_bytes": 1, "sha256": "a" * 64}]},
        {"files": [{"name": "model.gguf", "size_bytes": True, "sha256": "a" * 64}]},
        {
            "files": [
                {
                    "name": "model.gguf",
                    "size_bytes": MAX_REVISION_BYTES + 1,
                    "sha256": "a" * 64,
                }
            ]
        },
        {"owner_sub": "someone"},
        {"certified": True},
    ],
)
def test_rejects_authority_and_unsafe_or_oversize_manifests(change):
    with pytest.raises(ValidationError):
        RevisionCreate.model_validate({**manifest(), **change})


def test_full_revision_limit_cannot_be_bypassed_with_multiple_files():
    body = manifest(MAX_REVISION_BYTES)
    assert RevisionCreate.model_validate(body)
    body["files"].append(
        {"name": "tokenizer.json", "size_bytes": 1, "sha256": "b" * 64}
    )
    with pytest.raises(ValidationError, match="50 GB"):
        RevisionCreate.model_validate(body)


def test_case_colliding_names_are_rejected():
    body = manifest()
    body["files"].append({**body["files"][0], "name": "WEIGHTS.GGUF"})
    with pytest.raises(ValidationError, match="unique"):
        RevisionCreate.model_validate(body)


def test_uploads_are_disabled_by_default_and_bad_configuration_fails_closed(
    monkeypatch,
):
    monkeypatch.delenv("HYPERMESH_MODEL_UPLOADS_ENABLED", raising=False)
    with pytest.raises(HTTPException) as error:
        upload_policy()
    assert error.value.status_code == 503
    monkeypatch.setenv("HYPERMESH_MODEL_UPLOADS_ENABLED", "1")
    monkeypatch.setenv("HYPERMESH_MODEL_STORAGE_ACCOUNT", "../../bad")
    with pytest.raises(HTTPException):
        upload_policy()


@pytest.mark.parametrize(
    "client", ["hypermesh-native", "hypermesh-host-setup", "unrelated"]
)
def test_machine_and_other_client_sessions_cannot_upload(client):
    tenant = uuid.uuid4()
    mint = (
        mint_host_setup_session
        if client == "hypermesh-host-setup"
        else mint_tenant_session_jwt
    )
    token = mint(claims={"sub": "owner", "azp": client}, tenant_id=tenant)
    request = Request(
        {"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]}
    )
    with pytest.raises(HTTPException):
        principal(request)


def test_verified_browser_tenant_is_authority_and_header_is_only_crosscheck():
    tenant = uuid.uuid4()
    token = mint_tenant_session_jwt(
        claims={"sub": "owner", "azp": "controlplane-frontend"}, tenant_id=tenant
    )
    headers = [(b"authorization", f"Bearer {token}".encode())]
    assert principal(Request({"type": "http", "headers": headers})) == (tenant, "owner")
    with pytest.raises(HTTPException):
        principal(
            Request(
                {
                    "type": "http",
                    "headers": headers + [(b"x-tenant-id", str(uuid.uuid4()).encode())],
                }
            )
        )


@pytest.mark.parametrize(
    "state,expired", [("sealed", False), ("aborted", False), ("uploading", True)]
)
def test_terminal_or_expired_upload_never_gets_another_write_grant(state, expired):
    with pytest.raises(HTTPException):
        require_uploading(
            SimpleNamespace(
                state=state,
                expires_at=datetime.now(UTC) + timedelta(hours=-1 if expired else 1),
            )
        )


async def test_direct_azure_write_sas_is_disabled_until_bounded_broker():
    service = SimpleNamespace()
    policy = UploadPolicy(
        "modeltest", "quarantine", None, MAX_REVISION_BYTES, MAX_REVISION_BYTES, 5
    )
    with pytest.raises(HTTPException, match="Bounded model upload broker") as error:
        await AzureQuarantineStorage(service, policy).upload_url(
            blob_path(uuid.uuid4(), uuid.uuid4(), 0),
            expires_at=datetime.now(UTC) + timedelta(minutes=15),
        )
    assert error.value.status_code == 503


@pytest.mark.parametrize("version,kind", [(None, "BlockBlob"), ("v1", "AppendBlob")])
async def test_unversioned_or_non_block_blob_cannot_be_sealed(version, kind):
    class Blob:
        async def get_blob_properties(self):
            return SimpleNamespace(
                version_id=version, etag="etag", blob_type=kind, size=10
            )

    class Service:
        def get_blob_client(self, container, path):
            return Blob()

    policy = UploadPolicy("modeltest", "quarantine", None, 100, 200, 5)
    with pytest.raises(HTTPException):
        await AzureQuarantineStorage(Service(), policy).properties("uploads/file")


def test_production_app_mounts_private_models_api():
    from hypermesh_service.app import create_app

    assert "/api/v1/hypermesh/private-models/{revision_id}/complete" in set(create_app(enable_db_middleware=False).openapi()["paths"])
