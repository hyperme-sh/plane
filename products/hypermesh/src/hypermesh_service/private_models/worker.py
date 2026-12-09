"""Disposable scanner ingress and static-inspection worker entrypoints.

Run outside the API process, with the dedicated inspection managed identity and
purpose-specific report tokens. No model code, setup scripts or plugins run here.
"""

import argparse
import asyncio
import base64
import json
import logging
import os
import uuid
from urllib.parse import urlsplit

import httpx
from azure.core import MatchConditions
from azure.core.exceptions import AzureError
from azure.identity.aio import ManagedIdentityCredential
from azure.storage.blob.aio import BlobServiceClient
from azure.storage.queue.aio import QueueClient

from hypermesh_service.private_models.inspection import (
    InspectionRejected,
    hash_and_inspect,
)
from hypermesh_service.private_models.scan_contracts import ScanEvent

log = logging.getLogger("hypermesh.model_inspection")

# A full page may contain 32 * 64 events. With eight request slots and a
# hard 30-second request deadline, all 256 waves must fit before redelivery.
SCAN_PAGE_SIZE = 32
SCAN_EVENT_LIMIT = 64
SCAN_REQUEST_SLOTS = 8
SCAN_REQUEST_TIMEOUT = 30
SCAN_BATCH_TIMEOUT = (
    SCAN_PAGE_SIZE * SCAN_EVENT_LIMIT // SCAN_REQUEST_SLOTS * SCAN_REQUEST_TIMEOUT
    + 120
)
SCAN_VISIBILITY_TIMEOUT = SCAN_BATCH_TIMEOUT + 60


def decode_events(content: str) -> list[dict]:
    if len(content) > 90_000:
        raise ValueError("scan_message_size")
    if not content.lstrip().startswith(("{", "[")):
        content = base64.b64decode(content, validate=True).decode("utf-8")
    if len(content.encode()) > 65_536:
        raise ValueError("scan_message_size")
    payload = json.loads(content)
    events = payload if isinstance(payload, list) else [payload]
    if not 1 <= len(events) <= 64:
        raise ValueError("scan_message_count")
    valid = []
    for event in events:
        try:
            valid.append(ScanEvent.model_validate(event).model_dump(mode="json"))
        except ValueError:
            log.error("scan_ingress_event_rejected reason=invalid_schema")
    if not valid:
        raise ValueError("scan_message_no_valid_events")
    return valid


async def inspect_job(job: dict, service) -> dict:
    base = {"claim_id": job["claim_id"], "files": []}
    files = job["files"]
    if len(files) != 1 or not files[0]["name"].lower().endswith(".gguf"):
        return {
            **base,
            "status": "unsupported",
            "reason": "gguf_single_file_adapter_required",
        }
    source = files[0]
    client = service.get_blob_client(
        job["storage_container"], source["blob_path"], version_id=source["version_id"]
    )
    try:
        stream = await client.download_blob(
            etag=source["etag"],
            match_condition=MatchConditions.IfNotModified,
            max_concurrency=1,
        )
        result = await hash_and_inspect(
            stream.chunks(),
            size_bytes=source["size_bytes"],
            expected_sha256=source["expected_sha256"],
        )
    except InspectionRejected as error:
        return {**base, "status": "failed", "reason": str(error)}
    detected = result["detected"]
    return {
        **base,
        "status": "detected",
        "reason": "runtime_validation_required",
        "format": detected["format"],
        "architecture": detected["architecture"],
        "interfaces": detected["interfaces"],
        "context_length": detected["context_length"],
        **{
            key: detected[key]
            for key in (
                "tensor_count",
                "parameter_count",
                "weights_bytes",
                "tensor_types",
                "tokenizer",
                "quantization",
                "license_metadata",
            )
        },
        "files": [
            {
                "name": source["name"],
                "version_id": source["version_id"],
                "etag": source["etag"],
                "sha256": result["sha256"],
                "size_bytes": result["size_bytes"],
            }
        ],
    }


async def consume_once(queue, api):
    # Bound each page and in-flight API work; immediately drain another page
    # after progress rather than imposing a global 0.5 message/second ceiling.
    pending = {}
    async for message in queue.receive_messages(
        messages_per_page=SCAN_PAGE_SIZE, visibility_timeout=SCAN_VISIBILITY_TIMEOUT
    ):
        key = "invalid"
        try:
            events = decode_events(message.content)
        except ValueError:
            events = None
        if events:
            # Scheduling cannot discard an otherwise decoded scan batch.
            try:
                key = urlsplit(events[0]["data"]["blobUri"]).path.split("/")[3]
            except (ValueError, KeyError, IndexError):
                pass
        pending.setdefault(key, []).append((message, events))
        if sum(map(len, pending.values())) == SCAN_PAGE_SIZE:
            break
    ordered = []
    while pending:
        for key in list(pending):
            ordered.append(pending[key].pop(0))
            if not pending[key]:
                del pending[key]
    slots = asyncio.Semaphore(8)
    event_slots = asyncio.Semaphore(SCAN_REQUEST_SLOTS)

    async def submit(message, event):
        async with event_slots:
            async with asyncio.timeout(SCAN_REQUEST_TIMEOUT):
                result = await api.post("scan-results", json=event)
            if result.status_code in {400, 403, 404, 409, 410, 413, 422}:
                log.error(
                    "scan_ingress_rejected message=%s status=%s",
                    message.id,
                    result.status_code,
                )
                return
            result.raise_for_status()

    async def deliver(message, events):
        async with slots:
            try:
                if events is None:
                    log.error(
                        "scan_ingress_rejected message=%s reason=invalid_schema",
                        message.id,
                    )
                else:
                    results = await asyncio.gather(
                        *(submit(message, event) for event in events),
                        return_exceptions=True,
                    )
                    for result in results:
                        if isinstance(result, BaseException):
                            raise result
                await queue.delete_message(message)
                return 1
            except (AzureError, httpx.HTTPError, TimeoutError):
                log.error(
                    "scan_ingress_retry message=%s attempts=%s",
                    message.id,
                    message.dequeue_count,
                )
                return 0

    async with asyncio.timeout(SCAN_BATCH_TIMEOUT):
        return sum(
            await asyncio.gather(
                *(deliver(message, events) for message, events in ordered)
            )
        )


async def inspect_once(api, credential, tenant_id: uuid.UUID, claim_id: uuid.UUID):
    response = await api.post(
        "inspection-jobs/claim",
        json={"tenant_id": str(tenant_id), "claim_id": str(claim_id)},
    )
    response.raise_for_status()
    job = response.json()
    if job is None:
        return
    account = os.environ["HYPERMESH_MODEL_STORAGE_ACCOUNT"]
    container = os.environ["HYPERMESH_MODEL_QUARANTINE_CONTAINER"]
    try:
        if job["storage_account"] != account or job["storage_container"] != container:
            raise ValueError("inspection_storage_binding")
        async with BlobServiceClient(
            f"https://{account}.blob.core.windows.net",
            credential=credential,
            logging_enable=False,
        ) as service:
            async with asyncio.timeout(80 * 60):
                result = await inspect_job(job, service)
    except (AzureError, ValueError, TimeoutError) as error:
        reason = (
            "storage_binding"
            if isinstance(error, ValueError)
            else "inspection_timeout"
            if isinstance(error, TimeoutError)
            else "storage_unavailable"
        )
        failure = await api.post(
            f"{job['revision_id']}/inspection-failure",
            params={"tenant_id": str(tenant_id)},
            json={
                "claim_id": job["claim_id"],
                "attempt_id": str(uuid.uuid4()),
                "reason": reason,
            },
        )
        failure.raise_for_status()
        return failure.json()["status"] == "failed"
    report = await api.post(
        f"{job['revision_id']}/inspection-result",
        params={"tenant_id": str(tenant_id)},
        json=result,
    )
    report.raise_for_status()


def worker_token(mode: str):
    token_file = os.environ.get(f"HYPERMESH_MODEL_{mode.upper()}_TOKEN_FILE")
    if token_file:
        with open(token_file) as secret:
            token = secret.read(4097).strip()
    else:
        token = os.environ[f"HYPERMESH_MODEL_{mode.upper()}_TOKEN"]
    if not 32 <= len(token) <= 4096:
        raise ValueError("inspection_credential_configuration")
    return token


async def inspect_tenants(api, credential, tenants, claims):
    for tenant_id in tenants:
        try:
            completed = await inspect_once(
                api, credential, tenant_id, claims[tenant_id]
            )
        except (AzureError, httpx.HTTPError, ValueError, TimeoutError):
            log.error("model_inspection_retry tenant=%s", tenant_id)
        else:
            if completed is not False:
                claims[tenant_id] = uuid.uuid4()


async def run(mode: str):
    api_url = os.environ["HYPERMESH_MODEL_WORKER_API_URL"].rstrip("/") + "/"
    parsed = urlsplit(api_url)
    if (
        (
            parsed.scheme != "https"
            and not (
                parsed.scheme == "http"
                and parsed.hostname in ("127.0.0.1", "localhost", "::1")
            )
        )
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("inspection_api_configuration")
    account = os.environ["HYPERMESH_MODEL_STORAGE_ACCOUNT"]
    if not account.isalnum() or not account.islower() or not 3 <= len(account) <= 24:
        raise ValueError("inspection_storage_configuration")
    token = worker_token(mode)
    headers = {f"X-Model-{mode}-Token": token}
    tenants = [
        uuid.UUID(value.strip())
        for value in os.environ.get("HYPERMESH_MODEL_INSPECTION_TENANTS", "").split(",")
        if value.strip()
    ]
    if mode == "inspection" and not tenants:
        raise ValueError("inspection_tenants_required")
    claims = {tenant: uuid.uuid4() for tenant in tenants}
    async with (
        ManagedIdentityCredential(
            client_id=os.environ.get("AZURE_CLIENT_ID") or None
        ) as credential,
        httpx.AsyncClient(
            base_url=api_url,
            headers=headers,
            timeout=30,
            follow_redirects=False,
            trust_env=False,
        ) as api,
        QueueClient(
            f"https://{account}.queue.core.windows.net",
            "scan-results",
            credential=credential,
            logging_enable=False,
        ) as queue,
    ):
        while True:
            try:
                if mode == "scan":
                    if await consume_once(queue, api):
                        continue
                else:
                    await inspect_tenants(api, credential, tenants, claims)
            except (AzureError, httpx.HTTPError, ValueError, TimeoutError):
                log.error("model_worker_retry mode=%s", mode)
            await asyncio.sleep(2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("scan", "inspection"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    # Third-party HTTP logs must not expose signed request URLs or report credentials.
    for namespace in ("azure", "httpx", "httpcore"):
        logging.getLogger(namespace).setLevel(logging.CRITICAL)
    asyncio.run(run(args.mode))


if __name__ == "__main__":
    main()
