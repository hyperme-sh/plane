"""Private, versioned quarantine blobs accessed through managed identity."""

import os
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from fastapi import HTTPException

from hypermesh_service.private_models.contracts import MAX_REVISION_BYTES


@dataclass(frozen=True)
class UploadPolicy:
    account: str
    container: str
    client_id: str | None
    revision_limit: int
    tenant_quota: int
    active_limit: int
    owner_quota: int = MAX_REVISION_BYTES
    owner_active_limit: int = 2
    owner_revision_limit: int = 100
    tenant_revision_limit: int = 1000


def upload_policy() -> UploadPolicy:
    if os.environ.get("HYPERMESH_MODEL_UPLOADS_ENABLED") != "1":
        raise HTTPException(503, "Private model uploads are unavailable")
    account = os.environ.get("HYPERMESH_MODEL_STORAGE_ACCOUNT", "")
    container = os.environ.get("HYPERMESH_MODEL_QUARANTINE_CONTAINER", "")
    try:
        ceiling = int(
            os.environ.get("HYPERMESH_MODEL_MAX_BYTES", str(MAX_REVISION_BYTES))
        )
        quota = int(
            os.environ.get("HYPERMESH_MODEL_TENANT_QUOTA_BYTES", "200000000000")
        )
        active = int(os.environ.get("HYPERMESH_MODEL_ACTIVE_UPLOAD_LIMIT", "5"))
        owner_quota = int(
            os.environ.get(
                "HYPERMESH_MODEL_OWNER_QUOTA_BYTES", str(min(quota, ceiling))
            )
        )
        owner_active = int(
            os.environ.get(
                "HYPERMESH_MODEL_OWNER_ACTIVE_UPLOAD_LIMIT", str(min(active, 2))
            )
        )
        owner_revisions = int(
            os.environ.get("HYPERMESH_MODEL_OWNER_REVISION_LIMIT", "100")
        )
        tenant_revisions = int(
            os.environ.get("HYPERMESH_MODEL_TENANT_REVISION_LIMIT", "1000")
        )
        if not (
            re.fullmatch(r"[a-z0-9]{3,24}", account)
            and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{1,61})[a-z0-9]", container)
            and "--" not in container
            and 0 < ceiling <= MAX_REVISION_BYTES
            and quota >= ceiling
            and 0 < active <= 100
            and ceiling <= owner_quota <= quota
            and 0 < owner_active <= active
            and owner_active <= owner_revisions <= tenant_revisions <= 1000
            and active <= tenant_revisions
        ):
            raise ValueError()
    except ValueError:
        raise HTTPException(
            503, "Private model upload configuration is unavailable"
        ) from None
    return UploadPolicy(
        account,
        container,
        os.environ.get("AZURE_CLIENT_ID") or None,
        ceiling,
        quota,
        active,
        owner_quota,
        owner_active,
        owner_revisions,
        tenant_revisions,
    )


def blob_path(tenant_id: UUID, revision_id: UUID, index: int) -> str:
    # All path components are server-owned identifiers. No filenames or credentials.
    return f"uploads/{tenant_id}/{revision_id}/{index:04d}"


class AzureQuarantineStorage:
    def __init__(self, service, policy: UploadPolicy):
        self.service = service
        self.policy = policy

    async def upload_url(self, path: str, *, expires_at: datetime) -> str:
        # Direct SAS cannot bound byte/version use. This foundational slice must
        # remain closed until the bounded broker dependency replaces grants.
        raise HTTPException(503, "Bounded model upload broker is required")

    async def properties(self, path: str) -> dict:
        blob = self.service.get_blob_client(self.policy.container, path)
        properties = await blob.get_blob_properties()
        if (
            not properties.version_id
            or not properties.etag
            or properties.blob_type != "BlockBlob"
        ):
            raise HTTPException(409, "Upload must be a committed, versioned block blob")
        return {
            "blob_path": path,
            "version_id": properties.version_id,
            "etag": properties.etag,
            "size_bytes": properties.size,
        }


@asynccontextmanager
async def quarantine_storage(policy: UploadPolicy):
    from azure.core.exceptions import AzureError, ResourceNotFoundError
    from azure.identity.aio import ManagedIdentityCredential
    from azure.storage.blob.aio import BlobServiceClient

    # SDK tracing can expose SAS query strings. Never log request/response bodies.
    async with (
        ManagedIdentityCredential(client_id=policy.client_id) as credential,
        BlobServiceClient(
            f"https://{policy.account}.blob.core.windows.net",
            credential=credential,
            logging_enable=False,
        ) as service,
    ):
        try:
            yield AzureQuarantineStorage(service, policy)
        except ResourceNotFoundError:
            raise HTTPException(
                409, "Complete every declared file before sealing"
            ) from None
        except AzureError:
            raise HTTPException(
                503, "Model storage is unavailable; retry this request"
            ) from None
