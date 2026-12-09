"""Device-authenticated, exact-version read grants for assigned private lab jobs."""

import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from hypermesh_service.models import (
    HypermeshDevice,
    HypermeshJob,
    HypermeshModelValidation,
)
from hypermesh_service.private_models.database import transaction
from hypermesh_service.private_models.storage import blob_path
from hypermesh_service.private_models.validation import (
    assigned,
    enabled,
    require_sandboxing,
)
from hypermesh_service.tenant import require_tenant_id

router = APIRouter(prefix="/hypermesh/agent/jobs", tags=["private-model-delivery"])


@asynccontextmanager
async def delivery_storage(account):
    from azure.core.exceptions import AzureError
    from azure.identity.aio import ManagedIdentityCredential
    from azure.storage.blob.aio import BlobServiceClient

    client_id = os.environ.get("HYPERMESH_MODEL_DELIVERY_CLIENT_ID", "")
    if not client_id:
        raise HTTPException(503, "Private model delivery identity is unavailable")
    async with (
        ManagedIdentityCredential(client_id=client_id) as credential,
        BlobServiceClient(
            f"https://{account}.blob.core.windows.net",
            credential=credential,
            logging_enable=False,
        ) as service,
    ):
        try:
            yield service
        except AzureError:
            raise HTTPException(
                503, "Private model delivery storage is unavailable"
            ) from None


class GrantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision_id: uuid.UUID


async def signed_url(service, account, file, expires):
    from azure.storage.blob import BlobSasPermissions, generate_blob_sas

    start = datetime.now(UTC) - timedelta(minutes=5)
    key = await service.get_user_delegation_key(start, expires)
    token = generate_blob_sas(
        account_name=account,
        container_name="quarantine",
        blob_name=file["blob_path"],
        version_id=file["version_id"],
        user_delegation_key=key,
        permission=BlobSasPermissions(read=True),
        protocol="https",
        start=start,
        expiry=expires,
    )
    return (
        f"https://{account}.blob.core.windows.net/quarantine/"
        f"{quote(file['blob_path'], safe='/')}?versionid={quote(file['version_id'], safe='')}&{token}"
    )


@router.post("/{job_id}/model-grant")
async def grant(
    request: Request, response: Response, job_id: uuid.UUID, body: GrantRequest
):
    response.headers["Cache-Control"] = "no-store"
    from hypermesh_service.interfaces.api.routes import _require_device_auth, _store

    tenant = require_tenant_id(request)
    device = await _require_device_auth(request, _store(request), None)
    async def bound(session):
        row = await session.scalar(select(HypermeshModelValidation).where(
            HypermeshModelValidation.tenant_id == tenant,
            HypermeshModelValidation.lab_job_id == job_id,
            HypermeshModelValidation.revision_id == body.revision_id,
            HypermeshModelValidation.lab_device_id == device.id,
        ).with_for_update())
        if row is not None:
            enabled()
            actual = await session.get(HypermeshDevice, device.id, with_for_update=True, populate_existing=True)
            revision = await assigned(session, tenant, row, actual, check_authority=False)
            return row, revision, True
        from hypermesh_service.private_models.renter import authorize_in_session
        job = await session.scalar(select(HypermeshJob).where(
            HypermeshJob.tenant_id == tenant, HypermeshJob.id == job_id,
            HypermeshJob.device_id == device.id,
            HypermeshJob.source_ref == f"hmblob:{body.revision_id}",
            HypermeshJob.kind == "lease_start",
        ))
        if job is None or job.lease_id is None:
            raise HTTPException(404, "Assigned private model job not found")
        _, row, revision = await authorize_in_session(
            session, tenant, job.lease_id, job_id=job_id,
            device_id=device.id, check_authority=False,
            # Capacity was checked when the start was queued and dispatched. A
            # resumed or refreshed grant runs with a partial download on disk,
            # so it must not demand the full model size free again.
            require_download=False,
        )
        return row, revision, False

    async with transaction(tenant, release=True) as session:
        row, revision, lab_job = await bound(session)
        account = os.environ.get("HYPERMESH_MODEL_STORAGE_ACCOUNT", "")
        if (
            not re.fullmatch(r"[a-z0-9]{3,24}", account)
            or account != revision.storage_account
            or revision.storage_container != "quarantine"
            or os.environ.get("HYPERMESH_MODEL_QUARANTINE_CONTAINER") != "quarantine"
        ):
            raise HTTPException(503, "Private model storage binding is unavailable")
        file = revision.sealed_files[0]
        if file["blob_path"] != blob_path(tenant, revision.id, 0):
            raise HTTPException(409, "Private model sealed storage path differs")
        expires = datetime.now(UTC) + timedelta(minutes=15)
        if lab_job:
            expires = min(expires, row.expires_at)
        session.expunge(row)
        session.expunge(revision)
    if lab_job:
        await require_sandboxing(tenant, row)
    else:
        from hypermesh_service.private_models.renter import approved_authority
        await approved_authority(tenant, row)
    async with delivery_storage(account) as service:
        url = await signed_url(service, account, file, expires)
    if lab_job:
        await require_sandboxing(tenant, row)
    else:
        await approved_authority(tenant, row)
    refreshed = await _require_device_auth(request, _store(request), device.id)
    if refreshed.id != device.id:
        raise HTTPException(403, "Device credential changed while creating the read grant")
    # Remote I/O owns no SQL lock or pool connection. Recheck mutable state
    # before releasing the SAS to the device that requested it.
    async with transaction(tenant) as session:
        current, current_revision, current_lab = await bound(session)
        if (current_lab != lab_job or current.id != row.id or current.target != row.target
                or current.target_sha256 != row.target_sha256 or current.evidence != row.evidence
                or current_revision.storage_account != account
                or current_revision.storage_container != revision.storage_container
                or current_revision.sealed_files != revision.sealed_files):
            raise HTTPException(409, "Assignment changed while creating the read grant")
        return {
            "job_id": job_id,
            "revision_id": revision.id,
            "download_url": url,
            "version_id": file["version_id"],
            "etag": file["etag"],
            "sha256": row.target["file_sha256"],
            "size_bytes": row.target["size_bytes"],
            "expires_at": expires,
            "backend": row.target["backend"],
            "runtime_image_ref": row.target["runtime_image"],
            "configuration_sha256": row.target["configuration_sha256"],
        }
