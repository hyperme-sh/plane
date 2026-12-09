"""Dedicated bounded inventory/janitor worker; never shares uploader credentials."""

import argparse
import asyncio
import base64
import logging
import os
import re
import uuid
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx
from azure.core import MatchConditions
from azure.core.exceptions import AzureError
from azure.identity.aio import ManagedIdentityCredential
from azure.storage.blob.aio import BlobServiceClient
from azure.storage.queue.aio import QueueClient

log = logging.getLogger("hypermesh.model_operations")
PATH = re.compile(r"^uploads/([0-9a-f-]{36})/([0-9a-f-]{36})/([0-9]{4})$")
CONTAINER = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,61})[a-z0-9]$")
RECONCILE_CONCURRENCY = 16
RECONCILE_DEADLINE_SECONDS = 120
# One budget for the preflight phases (plans, reconciliation, staged blocks);
# cleanup, completion and health follow within the five-minute freshness window.
PREFLIGHT_DEADLINE_SECONDS = 120
COMPLETE_DEADLINE_SECONDS = 45
# Re-reading the plan for paths created after the first snapshot.
NEW_PATH_RESOLVE_SECONDS = 30
HEALTH_DEADLINE_SECONDS = 30


def quarantine_container():
    # Same configured name that uploads and persisted revision bindings use.
    name = os.environ.get("HYPERMESH_MODEL_QUARANTINE_CONTAINER", "")
    if not CONTAINER.fullmatch(name):
        raise ValueError("model_operations_container")
    return name


async def for_tenants(tenants, work, *, deadline=None):
    # Bounded concurrency and one whole-phase deadline: serial per-tenant calls
    # across many tenants must not push the health report past expiry. A failure
    # cancels the remaining tenants.
    gate = asyncio.Semaphore(RECONCILE_CONCURRENCY)

    async def one(tenant):
        async with gate:
            return tenant, await work(tenant)

    tasks = [asyncio.ensure_future(one(tenant)) for tenant in sorted(tenants, key=str)]
    try:
        async with asyncio.timeout(RECONCILE_DEADLINE_SECONDS if deadline is None else deadline):
            return dict(await asyncio.gather(*tasks))
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def reconcile_tenants(api, tenants, *, deadline=None):
    async def reconcile(tenant):
        response = await api.post("reconcile", params={"tenant_id": str(tenant)})
        response.raise_for_status()

    await for_tenants(tenants, reconcile, deadline=deadline)


async def retention_plans(api, tenants, *, deadline=None):
    # One bounded, concurrent read per tenant; the pass reuses the result
    # instead of re-reading it.
    async def fetch(tenant):
        response = await api.get("retention-plan", params={"tenant_id": str(tenant)})
        response.raise_for_status()
        return response.json()

    return await for_tenants(tenants, fetch, deadline=deadline)


STAGED_CONCURRENCY = 16
STAGED_DEADLINE_SECONDS = 120
STAGED_CACHE_SECONDS = 300
BLOCK_BYTES = 8388608


async def read_staged_blocks(container, staged, cache, *, deadline=None):
    """Validate staged (uncommitted) block lists with bounded work per pass.

    Every healthy pass reads every staged blob again: unchanged blob creation
    metadata does not imply unchanged block contents. Incomplete passes never
    publish a fresh healthy observation.
    """

    pending = [((blob.name, getattr(blob, "creation_time", None)), blob, limit)
               for blob, limit in staged]
    cache.clear()
    gate = asyncio.Semaphore(STAGED_CONCURRENCY)

    async def read(key, blob, limit):
        async with gate, asyncio.timeout(30):
            committed, blocks = await container.get_blob_client(blob.name).get_block_list(
                block_list_type="all", timeout=20
            )
        if committed:
            raise ValueError("model_committed_version_missing")
        count = (limit + BLOCK_BYTES - 1) // BLOCK_BYTES
        if len(blocks) > count:
            raise ValueError("model_uncommitted_inventory_unknown")
        indexes, sizes = set(), 0
        for block in blocks:
            try:
                name = base64.b64decode(block.id, validate=True).decode("ascii")
                if not re.fullmatch(r"hm-v0-[0-9]{8}", name):
                    raise ValueError()
                index = int(name[6:])
                if index in indexes or index >= count:
                    raise ValueError()
                indexes.add(index)
                if block.size != min(BLOCK_BYTES, limit - index * BLOCK_BYTES):
                    raise ValueError()
            except (ValueError, TypeError, UnicodeDecodeError):
                raise ValueError("model_uncommitted_inventory_invalid") from None
            sizes += block.size
        cache[key] = (asyncio.get_running_loop().time(), sizes)
        return sizes

    tasks = [asyncio.ensure_future(read(*item)) for item in pending]
    try:
        async with asyncio.timeout(STAGED_DEADLINE_SECONDS if deadline is None else deadline):
            sizes = await asyncio.gather(*tasks)
    except TimeoutError:
        raise ValueError("model_inventory_incomplete") from None
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return sum(sizes)


async def collect(api, service, queue, tenants, *, cursor=0, container_name="quarantine", staged_cache=None):
    # Report healthy only after a complete bounded account inventory and every
    # configured tenant's authoritative reconciliation. Partial data is no budget.
    loop = asyncio.get_running_loop()
    preflight_started = loop.time()

    def preflight_left():
        # The phases share one budget instead of each taking its own.
        return max(PREFLIGHT_DEADLINE_SECONDS - (loop.time() - preflight_started), 0.001)

    plans = await retention_plans(api, tenants, deadline=preflight_left())
    declared = {}
    for plan in plans.values():
        declared.update(plan["declared_files"])
    await reconcile_tenants(api, tenants, deadline=preflight_left())
    staged_cache = {} if staged_cache is None else staged_cache
    total, versions = 0, 0
    remaining = {}
    live = {}
    markers = []
    marker_keys = set()
    staged = []
    candidates = []
    container = service.get_container_client(container_name)
    # deletedwithversions lists deleted blobs that only retain versions; those
    # recoverable bytes count toward the physical budget.
    listed = []
    async for blob in container.list_blobs(
        include=["versions", "deleted", "deletedwithversions", "uncommittedblobs"]
    ):
        listed.append(blob)
        if len(listed) > 100_001:
            raise ValueError("model_inventory_incomplete")
    # Uploads can start between the plan snapshot and the listing. A path the
    # snapshot does not declare is resolved against a fresh authoritative plan
    # before the pass fails closed.
    def undeclared():
        for blob in listed:
            if getattr(blob, "has_versions_only", None):
                continue
            if blob.name.startswith("locks/") and PATH.fullmatch(blob.name[6:]):
                if blob.name[6:] not in declared:
                    return True
            elif blob.name not in declared:
                return True
        return False

    if undeclared():
        fresh = await retention_plans(api, tenants, deadline=NEW_PATH_RESOLVE_SECONDS)
        for plan in fresh.values():
            declared.update(plan["declared_files"])
        if undeclared():
            raise ValueError("model_inventory_undeclared")
    for blob in listed:
        if getattr(blob, "has_versions_only", None):
            # Marker for a deleted base blob; its versions are listed separately.
            continue
        versions += 1
        if versions > 100_000 or blob.size is None or blob.size < 0:
            raise ValueError("model_inventory_incomplete")
        total += blob.size
        if blob.name.startswith("locks/") and PATH.fullmatch(blob.name[6:]):
            # Zero-byte broker mutex markers; never customer writable.
            if blob.size != 0 or blob.name[6:] not in declared:
                raise ValueError("model_upload_lock_corrupt")
            # Deleted-but-recoverable mutex versions still count as present.
            held = PATH.fullmatch(blob.name[6:])
            marker_keys.add((held[1], held[2]))
            if not blob.deleted:
                if not blob.version_id:
                    raise ValueError("model_upload_lock_unversioned")
                markers.append(blob)
            continue
        match = PATH.fullmatch(blob.name)
        if not match or uuid.UUID(match[1]) not in tenants:
            raise ValueError("model_inventory_unknown_path")
        # Deleted/recoverable bytes count until Azure retention actually removes
        # them. Do not pretend a soft-delete reduces the physical budget.
        tenant = uuid.UUID(match[1])
        key = (tenant, match[2])
        remaining[key] = remaining.get(key, 0) + 1
        if not blob.version_id:
            # An ETag/size identifies committed content. Never classify a
            # committed legacy blob as an empty staged upload.
            if getattr(blob, "etag", None) is not None or blob.size != 0 or blob.deleted:
                raise ValueError("model_committed_version_missing")
            limit = declared.get(blob.name)
            if limit is None:
                raise ValueError("model_uncommitted_inventory_unknown")
            staged.append((blob, limit))
            candidates.append((blob, tenant, key, int(match[3]), False))
            live[key] = live.get(key, 0) + 1
            continue
        if blob.deleted:
            continue
        live[key] = live.get(key, 0) + 1
        candidates.append((blob, tenant, key, int(match[3]), False))
    total += await read_staged_blocks(container, staged, staged_cache, deadline=preflight_left())
    for marker in markers:
        match = PATH.fullmatch(marker.name[6:])
        tenant = uuid.UUID(match[1])
        key = (tenant, match[2])
        # Recoverable (soft-deleted) data does not hold the marker: deleting it
        # now lets both retention periods run in parallel. Live or staged data does.
        if not live.get(key):
            candidates.append((marker, tenant, key, int(match[3]), True))

    async def clean(candidate):
        blob, tenant, key, index, marker = candidate
        async with asyncio.timeout(30):
            response = await api.post("cleanup-claim", json={
                "tenant_id": str(tenant), "revision_id": key[1], "index": index,
                "version_id": blob.version_id, "created_at": blob.creation_time.isoformat(),
                "lock_marker": marker,
            })
        response.raise_for_status()
        claim = response.json()
        if not claim.get("allowed"):
            return
        if (claim.get("path") != blob.name or claim.get("container") != container_name
                or claim.get("account") != service.account_name):
            raise ValueError("model_cleanup_binding")
        async with asyncio.timeout(30):
            if blob.version_id is None:
                # Coordinate with stage/commit through the broker's file mutex.
                # Authorization already requires the revision's grants to expire.
                from hypermesh_service.private_models.upload_broker import file_lock
                async with file_lock(service, {"container": container_name, "path": blob.name}) as base:
                    committed, _ = await base.get_block_list(block_list_type="all", timeout=20)
                    if committed:
                        raise ValueError("model_cleanup_staged_became_committed")
                    await base.delete_blob(timeout=20)
            else:
                await container.get_blob_client(blob.name, version_id=blob.version_id).delete_blob(
                    etag=blob.etag, match_condition=MatchConditions.IfNotModified, timeout=20)
        # Soft-deleted/recoverable data retains its reservation until a later
        # complete inventory no longer returns it. Never decrement here.

    started = asyncio.get_running_loop().time()
    count, processed = len(candidates), 0
    while processed < min(count, 256):
        if asyncio.get_running_loop().time() - started >= 45:
            break
        batch = [candidates[(cursor + i) % count]
                 for i in range(processed, min(processed + 8, count, 256))]
        await asyncio.gather(*(clean(candidate) for candidate in batch))
        processed += len(batch)
    next_cursor = (cursor + processed) % count if count else 0
    async def complete_deleted(tenant):
        for revision in plans[tenant]["deletion_revisions"]:
            # Data and mutex versions must both be absent from this inventory
            # before the revision completes and its account entries are released.
            if not remaining.get((tenant, revision)) and (str(tenant), revision) not in marker_keys:
                response = await api.post(
                    f"{revision}/cleanup-complete", params={"tenant_id": str(tenant)}
                )
                response.raise_for_status()

    await for_tenants(tenants, complete_deleted, deadline=COMPLETE_DEADLINE_SECONDS)
    oldest = 0
    async for message in queue.peek_messages(max_messages=32):
        oldest = max(
            oldest, int((datetime.now(UTC) - message.inserted_on).total_seconds())
        )
    return total, versions, oldest, next_cursor


PASS_WORK_DEADLINE_SECONDS = 150


async def maintain(api, service, queue, tenants, *, cursor=0, container_name="quarantine", staged_cache=None):
    # One absolute deadline covers reconciliation, inventory, cleanup and
    # completion; health publication then has its own short one. Together they
    # stay well inside the five-minute freshness window even with the sleep
    # between passes, however slow each individual call is.
    async with asyncio.timeout(PASS_WORK_DEADLINE_SECONDS):
        total, versions, oldest, next_cursor = await collect(
            api, service, queue, tenants, cursor=cursor, container_name=container_name,
            staged_cache=staged_cache,
        )

    async def publish(tenant):
        # Stamped when sent, so a slow earlier report cannot age later ones.
        now = datetime.now(UTC).isoformat()
        response = await api.post(
            "storage-health",
            json={
                "tenant_id": str(tenant),
                "account": service.account_name,
                "observed_at": now,
                "janitor_at": now,
                "physical_bytes": total,
                "version_count": versions,
                "queue_age_seconds": oldest,
                "healthy": oldest <= 300,
            },
        )
        response.raise_for_status()

    await for_tenants(tenants, publish, deadline=HEALTH_DEADLINE_SECONDS)
    return {"physical_bytes": total, "versions": versions, "queue_age_seconds": oldest, "next_cursor": next_cursor}


def operations_token():
    with open(os.environ["HYPERMESH_MODEL_OPERATIONS_TOKEN_FILE"]) as file:
        return file.read(4097).strip()


async def run():
    account = os.environ["HYPERMESH_MODEL_STORAGE_ACCOUNT"]
    url = os.environ["HYPERMESH_MODEL_WORKER_API_URL"].rstrip("/") + "/"
    parsed = urlsplit(url)
    if (
        not re.fullmatch(r"[a-z0-9]{3,24}", account)
        or parsed.scheme != "https"
        or parsed.username
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("model_operations_configuration")
    token = await asyncio.to_thread(operations_token)
    if not 32 <= len(token) <= 4096:
        raise ValueError("model_operations_credential")
    tenants = {
        uuid.UUID(value.strip())
        for value in os.environ["HYPERMESH_MODEL_INSPECTION_TENANTS"].split(",")
        if value.strip()
    }
    if not tenants or len(tenants) > 64:
        raise ValueError("model_operations_tenants")
    async with (
        ManagedIdentityCredential(
            client_id=os.environ["AZURE_CLIENT_ID"]
        ) as credential,
        BlobServiceClient(
            f"https://{account}.blob.core.windows.net",
            credential=credential,
            logging_enable=False,
        ) as service,
        QueueClient(
            f"https://{account}.queue.core.windows.net",
            "scan-results",
            credential=credential,
            logging_enable=False,
        ) as queue,
        httpx.AsyncClient(
            base_url=url,
            headers={"X-Model-Operations-Token": token},
            timeout=30,
            follow_redirects=False,
            trust_env=False,
        ) as api,
    ):
        cursor = 0
        container_name = quarantine_container()
        staged_cache = {}
        while True:
            try:
                report = await maintain(
                    api, service, queue, tenants, cursor=cursor,
                    container_name=container_name, staged_cache=staged_cache,
                )
                cursor = report["next_cursor"]
                log.info(
                    "model_operations_inventory bytes=%s versions=%s queue_age=%s",
                    report["physical_bytes"],
                    report["versions"],
                    report["queue_age_seconds"],
                )
            except (AzureError, httpx.HTTPError, ValueError, TimeoutError):
                # No new healthy report: write grants close automatically after
                # five minutes. Never log exception bodies with provider URLs.
                log.error("model_operations_failed")
            await asyncio.sleep(60)


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    logging.basicConfig(level=logging.INFO)
    for name in ("azure", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    asyncio.run(run())


if __name__ == "__main__":
    main()
