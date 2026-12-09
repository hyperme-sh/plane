"""Explicit Plane owner command for the private s3r.ch TEST catalog."""

import argparse
import asyncio
from contextlib import contextmanager
import json
import os
import sys
from uuid import UUID, uuid5

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import async_sessionmaker

from controlplane_api.config import settings
from controlplane_db.session import async_engine_from_url
from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
from hypermesh_service.identity_authority import tenant_is_active
from hypermesh_service.models import HypermeshCatalogEntry, HypermeshHardwareClass
from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME

TENANT = UUID("afee9b29-1706-5590-bbbf-e58df8945ac0")
ORGANIZATION = "s3rch-primary"
HOST = "J4012-1"
CLASS = "nx-volume"
ARTIFACT = {
    "catalog_id": "qwen-2.5-7b-q4",
    "digest": "sha256:65b8fcd92af6b4fefa935c625d1ac27ea29dcb6ee14589c55a8f115ceaaa1423",
    "size_bytes": 4_683_074_240,
    "source_ref": "bartowski/Qwen2.5-7B-Instruct-GGUF@8c2fd26a844d07c5b88ba9b1fd61989effec8593/Qwen2.5-7B-Instruct-Q4_K_M.gguf",
    "benchmark_revision": "e1f4f5cead7f87786b0c92103cac9e12a17c22b5",
}


class CatalogRefusal(ValueError):
    pass


@contextmanager
def checkpoint(stage):
    try:
        yield
    except CatalogRefusal:
        raise
    except Exception:
        raise CatalogRefusal(stage) from None


def candidate(fixture, deployment):
    execution = {
        "container_mode": "unattended", "model_host": HOST, "model_family": "qwen",
        "model_artifact": ARTIFACT,
    }
    execution_with_declaration = execution | {"certification": {"class_id": CLASS, "pack_id": "pack-v1"}}
    if (deployment != "test" or fixture.get("schema_version") != 1
            or fixture.get("environment") != "test" or fixture.get("tenant") != "s3rch"
            or fixture.get("organization") != ORGANIZATION
            or fixture.get("execution") not in (execution, execution_with_declaration)):
        raise ValueError("Exact s3r.ch TEST benchmark declaration required")
    hardware = {
        "id": uuid5(TENANT, CLASS), "tenant_id": TENANT, "class_id": CLASS,
        "vendor": "Seeed", "sku": "Super J4012", "module": "Orin NX 16GB", "memory_gb": 16,
        "public_sku": False, "path_b_suite_id": "", "hourly_rate_cents": 0,
        "advertised_envelope": "Dedicated s3r.ch TEST model host",
    }
    catalog = {
        "id": uuid5(TENANT, ARTIFACT["catalog_id"]), "tenant_id": TENANT, "catalog_id": ARTIFACT["catalog_id"],
        "artifact_name": "Qwen2.5-7B-Instruct-Q4_K_M.gguf", "class_id": CLASS,
        "file_hash": ARTIFACT["digest"], "image_ref": SEEDED_LLAMA_RUNTIME,
        "quant": "Q4_K_M", "format": "gguf", "runtime": "nvidia", "advertised_context": 4096,
        "onboarding_source_ref": ARTIFACT["source_ref"], "size_bytes": ARTIFACT["size_bytes"],
        "per_1k_token_cents": 0, "loaded_hour_min_cents": 0, "origin": "lab",
    }
    return hardware, catalog


async def apply(session, table, key, values, *, ready=False, initial=None):
    if not ready:
        statement = insert(table).values(**values, **(initial or {})).on_conflict_do_nothing(
            index_elements=[table.tenant_id, getattr(table, key)]).returning(table.id)
        changed = (await session.scalar(statement)) is not None
    else:
        changed = False
    row = await session.scalar(select(table).where(table.tenant_id == TENANT, getattr(table, key) == values[key]))
    # The qualified owner may later record certification and measured rates.
    if row is None or any(getattr(row, field) != value for field, value in values.items()):
        raise ValueError("Existing TEST catalog or hardware authority differs")
    return changed


async def reconcile(fixture, action):
    with checkpoint("declaration"):
        hardware, catalog = candidate(fixture, os.environ.get("HYPERMESH_DEPLOYMENT_TIER"))
    ready = action == "ready"
    with checkpoint("transaction"):
        if not settings.database_url:
            raise ValueError("The configured Plane owner database is required")
        engine = async_engine_from_url(settings.database_url)
        try:
            sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
            async with sessions.begin() as session:
                with checkpoint("tenant"):
                    if ready:
                        await session.execute(text("SET TRANSACTION READ ONLY"))
                    await set_current_tenant_id_guc(session, TENANT)
                    if not await tenant_is_active(session, TENANT):
                        raise ValueError("Active s3r.ch TEST tenant required")
                with checkpoint("hardware"):
                    hardware_changed = await apply(session, HypermeshHardwareClass, "class_id", hardware, ready=ready)
                with checkpoint("model"):
                    catalog_changed = await apply(session, HypermeshCatalogEntry, "catalog_id", catalog, ready=ready,
                                                  initial={"certified": False})
        finally:
            await engine.dispose()
    return {"changed": hardware_changed or catalog_changed, "tenant": str(TENANT), "catalog_id": catalog["catalog_id"]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("apply", "ready"))
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(16385)
        if len(raw) > 16384:
            raise ValueError("Bounded TEST declaration required")
        print(json.dumps(asyncio.run(reconcile(json.loads(raw), args.action))))
    except CatalogRefusal as error:
        raise SystemExit("test-forum-catalog:" + str(error)) from None
    except Exception:
        raise SystemExit("test-forum-catalog:input") from None
