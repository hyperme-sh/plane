"""Bounded browser ingress. No Azure write SAS is exposed to an uploader."""

import asyncio
import base64
import hmac
import json
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import httpx
from azure.core import MatchConditions
from azure.core.exceptions import AzureError, ResourceExistsError, ResourceNotFoundError
from azure.identity.aio import ManagedIdentityCredential
from azure.storage.blob.aio import BlobServiceClient
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field

from hypermesh_service.credential_guard import UPLOAD_BROKER, guard_credential
from hypermesh_service.private_models.contracts import FileGrant
from hypermesh_service.private_models.database import transaction
from hypermesh_service.private_models.operations import require_storage_health
from hypermesh_service.private_models.routes import (
    get_active_tenant_role_member,
    owned_revision,
    require_uploading,
)
from hypermesh_service.private_models.storage import blob_path, upload_policy

BLOCK_BYTES = 8 * 1024 * 1024
slots = asyncio.Semaphore(4)
internal = APIRouter(
    prefix="/hypermesh/internal/private-models", tags=["model-upload-broker"]
)


def signing_key():
    key = os.environ.get(UPLOAD_BROKER, "")
    guard_credential(key, UPLOAD_BROKER)
    others = [
        os.environ.get(f"HYPERMESH_MODEL_{purpose}_TOKEN", "")
        for purpose in ("SCAN", "INSPECTION", "OPERATIONS")
    ]
    if not 32 <= len(key) <= 4096 or key in others:
        raise HTTPException(503, "Bounded model upload service is unavailable")
    return key.encode()


traffic = {}
inflight = {}
writing = {}


@asynccontextmanager
async def upload_slot(request):
    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "Model upload grant required")
    claims = decode(authorization[7:])
    actor = (claims["tenant"], claims["owner"])
    now = time.monotonic()
    for key, (start, count) in list(traffic.items()):
        if start < now - 60 and not inflight.get(key):
            del traffic[key]
    if len(traffic) >= 4096 and actor not in traffic:
        raise HTTPException(503, "Upload capacity is unavailable")
    start, count = traffic.get(actor, (now, 0))
    if now - start >= 1:
        start, count = now, 0
    if count >= 32 or inflight.get(actor, 0) >= 2:
        raise HTTPException(
            429, "Upload rate limit reached; retry", headers={"Retry-After": "1"}
        )
    if (
        sum(inflight.values()) >= 16
        or sum(value for key, value in inflight.items() if key[0] == actor[0]) >= 4
    ):
        raise HTTPException(
            429, "Upload body capacity is busy; retry", headers={"Retry-After": "1"}
        )
    traffic[actor] = (start, count + 1)
    inflight[actor] = inflight.get(actor, 0) + 1
    try:
        yield
    finally:
        inflight[actor] -= 1
        if not inflight[actor]:
            del inflight[actor]


@asynccontextmanager
async def storage_slot(request):
    tenant = decode(request.headers["Authorization"][7:])["tenant"]
    if writing.get(tenant):
        raise HTTPException(
            429, "Tenant storage operation is busy; retry", headers={"Retry-After": "1"}
        )
    writing[tenant] = True
    acquired = False
    try:
        async with asyncio.timeout(1):
            await slots.acquire()
        acquired = True
        yield
    except TimeoutError:
        raise HTTPException(
            503, "Storage capacity is busy; retry", headers={"Retry-After": "1"}
        ) from None
    finally:
        if acquired:
            slots.release()
        writing.pop(tenant, None)


def decode(token):
    try:
        if len(token) > 6000:
            raise ValueError()
        payload, signature = token.split(".")
        if not hmac.compare_digest(
            hmac.digest(signing_key(), payload.encode(), "sha256").hex(), signature
        ):
            raise ValueError()
        body = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if (
            set(body) != {"v", "tenant", "owner", "revision", "file", "exp"}
            or body["v"] != 1
            or not isinstance(body["exp"], int)
            or not time.time() < body["exp"] <= time.time() + 901
            or type(body["file"]) is not int
            or not 0 <= body["file"] < 64
            or not isinstance(body["tenant"], str)
            or not isinstance(body["revision"], str)
            or not isinstance(body["owner"], str)
            or not 1 <= len(body["owner"]) <= 512
        ):
            raise ValueError()
        uuid.UUID(body["tenant"])
        uuid.UUID(body["revision"])
        return body
    except (ValueError, TypeError, KeyError, UnicodeDecodeError):
        raise HTTPException(401, "Model upload grant is invalid or expired") from None


def grants(row, expires):
    origin = os.environ.get("HYPERMESH_MODEL_UPLOAD_BROKER_URL", "").rstrip("/")
    url = urlsplit(origin)
    if (
        url.scheme != "https"
        or not url.netloc
        or url.username
        or url.query
        or url.fragment
        or url.path
    ):
        raise HTTPException(503, "Bounded model upload origin is unavailable")
    result = []
    key = signing_key()
    for index, file in enumerate(row.manifest):
        body = {
            "v": 1,
            "tenant": str(row.tenant_id),
            "owner": row.owner_sub,
            "revision": str(row.id),
            "file": index,
            "exp": int(expires.timestamp()),
        }
        payload = (
            base64.urlsafe_b64encode(
                json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
            )
            .decode()
            .rstrip("=")
        )
        token = payload + "." + hmac.digest(key, payload.encode(), "sha256").hex()
        result.append(
            FileGrant(
                name=file["name"],
                upload_url=f"{origin}/v1/uploads/{row.id}/files/{index}",
                upload_token=token,
                block_bytes=BLOCK_BYTES,
            )
        )
    return result


class Authorization(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=1, max_length=6000, repr=False)


@internal.post("/upload-authorization")
async def authorize(request: Request, body: Authorization):
    presented = request.headers.get("X-Model-Upload-Broker-Key", "").encode()
    if not hmac.compare_digest(signing_key(), presented):
        raise HTTPException(401, "Purpose-bound upload broker credential required")
    claims = decode(body.token)
    tenant = uuid.UUID(claims["tenant"])
    async with transaction(tenant) as session:
        if (
            await get_active_tenant_role_member(
                session, tenant, keycloak_sub=claims["owner"], role="renter"
            )
            is None
        ):
            raise HTTPException(403, "Model uploader permission changed")
        row = await owned_revision(
            session, tenant, claims["owner"], uuid.UUID(claims["revision"])
        )
        require_uploading(row)
        policy = upload_policy()
        if (
            row.storage_account != policy.account
            or row.storage_container != policy.container
        ):
            raise HTTPException(409, "Model storage binding changed")
        await require_storage_health(session, tenant, policy.account)
        if claims["file"] >= len(row.manifest):
            raise HTTPException(
                409, "Model manifest no longer contains the upload target"
            )
        file = row.manifest[claims["file"]]
        return {
            "account": row.storage_account,
            "container": policy.container,
            "path": blob_path(tenant, row.id, claims["file"]),
            "size_bytes": file["size_bytes"],
            "sha256": file["sha256"],
        }


@asynccontextmanager
async def storage():
    async with (
        ManagedIdentityCredential(client_id=os.environ["AZURE_CLIENT_ID"]) as identity,
        BlobServiceClient(
            f"https://{os.environ['HYPERMESH_MODEL_STORAGE_ACCOUNT']}.blob.core.windows.net",
            credential=identity,
            logging_enable=False,
        ) as service,
    ):
        yield service


async def scope(request, revision, index):
    token = request.headers.get("Authorization", "")
    if not token.startswith("Bearer "):
        raise HTTPException(401, "Model upload grant required")
    token = token[7:]
    claims = decode(token)
    if claims["revision"] != str(revision) or claims["file"] != index:
        raise HTTPException(403, "Model upload target differs")
    url = os.environ["HYPERMESH_MODEL_UPLOAD_AUTHORIZATION_URL"]
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.username or parsed.query or parsed.fragment:
        raise HTTPException(503, "Upload authorization service unavailable")
    async with httpx.AsyncClient(
        timeout=20, follow_redirects=False, trust_env=False
    ) as client:
        response = await client.post(
            url,
            headers={"X-Model-Upload-Broker-Key": signing_key().decode()},
            json={"token": token},
        )
    if response.status_code in (401, 403, 404, 409, 410):
        raise HTTPException(
            response.status_code, "Model upload permission is unavailable"
        )
    if response.status_code != 200:
        raise HTTPException(503, "Model upload authorization unavailable")
    spec = response.json()
    expected = blob_path(uuid.UUID(claims["tenant"]), revision, index)
    if (
        spec.get("account") != os.environ.get("HYPERMESH_MODEL_STORAGE_ACCOUNT")
        or spec.get("container") != os.environ.get("HYPERMESH_MODEL_QUARANTINE_CONTAINER")
        or spec.get("path") != expected
        or type(spec.get("size_bytes")) is not int
        or not 0 < spec["size_bytes"] <= 50_000_000_000
        or not re.fullmatch(r"[0-9a-f]{64}", spec.get("sha256", ""))
    ):
        raise HTTPException(503, "Model upload storage binding unavailable")
    return spec


@asynccontextmanager
async def file_lock(service, spec):
    marker = service.get_blob_client(spec["container"], "locks/" + spec["path"])
    try:
        await marker.upload_blob(b"", overwrite=False, timeout=20)
    except ResourceExistsError:
        pass
    try:
        lease = await marker.acquire_lease(lease_duration=60, timeout=20)
    except AzureError:
        raise HTTPException(
            409, "Another file upload operation is in progress; retry"
        ) from None
    try:
        async with asyncio.timeout(30):
            yield service.get_blob_client(spec["container"], spec["path"])
    finally:
        await lease.release(timeout=20)


def block_id(index):
    return base64.b64encode(f"hm-v0-{index:08d}".encode()).decode()


async def existing(blob, spec):
    try:
        properties = await blob.get_blob_properties(timeout=20)
    except ResourceNotFoundError:
        return False
    if (
        properties.size != spec["size_bytes"]
        or properties.metadata.get("expected_sha256") != spec["sha256"]
    ):
        raise HTTPException(
            409, "Committed model file differs from the upload manifest"
        )
    return True


def create_app():
    app = FastAPI(
        title="Hypermesh bounded model upload",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    origins = os.environ.get("HYPERMESH_MODEL_UPLOAD_ORIGINS", "").split(",")
    if (
        not origins
        or len(origins) > 32
        or any(
            not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]+)?", value)
            for value in origins
        )
    ):
        raise ValueError("Explicit HTTPS upload origins required")

    @app.exception_handler(httpx.HTTPError)
    @app.exception_handler(AzureError)
    async def storage_error(request, exception):
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=503,
            content={"detail": "Model storage operation is unavailable; retry"},
        )

    @app.exception_handler(TimeoutError)
    async def timeout_error(request, exception):
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=503,
            content={"detail": "Model upload operation timed out; retry"},
        )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_methods=["PUT", "POST"],
        allow_headers=["Authorization", "Content-Type"],
        allow_credentials=False,
    )

    @app.put("/v1/uploads/{revision}/files/{index}/blocks/{part}")
    async def put(request: Request, revision: uuid.UUID, index: int, part: int):
        async with upload_slot(request):
            spec = await scope(request, revision, index)
            count = (spec["size_bytes"] + BLOCK_BYTES - 1) // BLOCK_BYTES
            if not 0 <= part < count:
                raise HTTPException(413, "Model block exceeds the declared manifest")
            length = min(BLOCK_BYTES, spec["size_bytes"] - part * BLOCK_BYTES)
            if request.headers.get("Content-Length") != str(length):
                raise HTTPException(
                    413, "Model block length differs from the declared manifest"
                )
            data = bytearray()
            async with asyncio.timeout(30):
                async for piece in request.stream():
                    if len(data) + len(piece) > length:
                        raise HTTPException(413, "Model block exceeds declared length")
                    data.extend(piece)
            if len(data) != length:
                raise HTTPException(400, "Model block is incomplete")
            async with storage_slot(request):
                # Permission may change during a slow body read or capacity wait.
                spec = await scope(request, revision, index)
                async with storage() as service, file_lock(service, spec) as blob:
                    if await existing(blob, spec):
                        return {"committed": True}
                    await blob.stage_block(
                        block_id(part), bytes(data), length=length, timeout=20
                    )
            return {"committed": False}

    @app.post("/v1/uploads/{revision}/files/{index}/commit")
    async def commit(request: Request, revision: uuid.UUID, index: int):
        async with upload_slot(request), storage_slot(request):
            spec = await scope(request, revision, index)
            async with storage() as service, file_lock(service, spec) as blob:
                if not await existing(blob, spec):
                    count = (spec["size_bytes"] + BLOCK_BYTES - 1) // BLOCK_BYTES
                    await blob.commit_block_list(
                        [block_id(part) for part in range(count)],
                        metadata={"expected_sha256": spec["sha256"]},
                        etag="*",
                        match_condition=MatchConditions.IfMissing,
                        timeout=20,
                    )
            return {"committed": True}

    return app
