"""Read-only user-delegation SAS for the agent update container.

The credential is the plane's managed identity. This module does not read
a storage account key or a connection string from the environment.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from hypermesh_service.updates.source import (
    MAX_MANIFEST_BYTES,
    ManifestRejected,
    UpdateSourceUnavailable,
    is_artifact_blob,
    is_manifest_blob,
)

logger = logging.getLogger("hypermesh_service.updates")

BLOB_HOST = "blob.core.windows.net"
_SKEW = timedelta(minutes=5)
_KEY_LIFETIME = timedelta(hours=1)


def user_delegation_read_sas(
    *,
    account_name: str,
    container_name: str,
    blob_name: str,
    user_delegation_key: object,
    starts_at: datetime,
    expires_at: datetime,
) -> str:
    """HTTPS URL with a read-only user-delegation SAS. Do not log the result."""

    from azure.storage.blob import BlobSasPermissions, generate_blob_sas

    if not is_artifact_blob(blob_name):
        raise UpdateSourceUnavailable("blob_name")
    token = generate_blob_sas(
        account_name=account_name,
        container_name=container_name,
        blob_name=blob_name,
        user_delegation_key=user_delegation_key,
        permission=BlobSasPermissions(read=True),
        expiry=expires_at,
        start=starts_at,
        protocol="https",
    )
    path = quote(blob_name, safe="/")
    return f"https://{account_name}.{BLOB_HOST}/{container_name}/{path}?{token}"


class AzureUserDelegationStore:
    """Manifest reads and read-only SAS via one managed identity."""

    def __init__(self, *, account: str, container: str, client_id: str | None) -> None:
        self._account = account
        self._container = container
        self._client_id = client_id
        self._endpoint = f"https://{account}.{BLOB_HOST}"
        self._credential = None
        self._service = None
        self._key: tuple[datetime, datetime, object] | None = None
        logging.getLogger("azure").setLevel(logging.WARNING)

    async def aclose(self) -> None:
        self._key = None
        service = self._service
        self._service = None
        credential = self._credential
        self._credential = None
        if service is not None:
            await service.close()
        if credential is not None:
            await credential.close()

    async def read_blob(self, name: str) -> bytes | None:
        result = await self.read_timed_manifest(name)
        return result[0] if result is not None else None

    async def read_timed_manifest(self, name: str) -> tuple[bytes, datetime] | None:
        if not is_manifest_blob(name):
            raise UpdateSourceUnavailable("blob_name")
        try:
            service = await self._service_client()
            blob = service.get_blob_client(self._container, name)
            stream = await blob.download_blob(offset=0, length=MAX_MANIFEST_BYTES + 1)
            data = await stream.readall()
        except UpdateSourceUnavailable:
            raise
        except Exception as exc:
            if _is_blob_missing(exc):
                return None
            logger.warning("agent update blob read failed: %s", type(exc).__name__)
            raise UpdateSourceUnavailable("storage_unreachable") from None
        if len(data) > MAX_MANIFEST_BYTES:
            raise ManifestRejected("size")
        return data, stream.properties.last_modified

    async def read_only_url(self, name: str, *, expires_at: datetime) -> str:
        if expires_at.tzinfo is None:
            raise UpdateSourceUnavailable("clock")
        expires_at = expires_at.astimezone(UTC)
        now = datetime.now(UTC)
        starts_at = min(now, expires_at) - _SKEW
        if starts_at >= expires_at:
            starts_at = expires_at - timedelta(seconds=1)
        try:
            key = await self._delegation_key(starts_at, expires_at)
            return user_delegation_read_sas(
                account_name=self._account,
                container_name=self._container,
                blob_name=name,
                user_delegation_key=key,
                starts_at=starts_at,
                expires_at=expires_at,
            )
        except UpdateSourceUnavailable:
            raise
        except Exception as exc:
            logger.warning("agent update sas failed: %s", type(exc).__name__)
            raise UpdateSourceUnavailable("storage_unreachable") from None

    async def _delegation_key(self, starts_at: datetime, expires_at: datetime) -> object:
        cached = self._key
        if cached is not None and cached[0] <= starts_at and cached[1] >= expires_at:
            return cached[2]
        key_start = min(starts_at, datetime.now(UTC) - _SKEW)
        key_expiry = max(expires_at, datetime.now(UTC) + _KEY_LIFETIME)
        service = await self._service_client()
        key = await service.get_user_delegation_key(key_start, key_expiry)
        self._key = (key_start, key_expiry, key)
        return key

    async def _service_client(self):
        if self._service is not None:
            return self._service
        from azure.identity.aio import ManagedIdentityCredential
        from azure.storage.blob.aio import BlobServiceClient

        if self._credential is None:
            self._credential = ManagedIdentityCredential(client_id=self._client_id)
        self._service = BlobServiceClient(self._endpoint, credential=self._credential)
        return self._service


def _is_blob_missing(exc: Exception) -> bool:
    try:
        from azure.core.exceptions import ResourceNotFoundError
    except Exception:
        return False
    if not isinstance(exc, ResourceNotFoundError):
        return False
    return getattr(exc, "error_code", None) == "BlobNotFound"
