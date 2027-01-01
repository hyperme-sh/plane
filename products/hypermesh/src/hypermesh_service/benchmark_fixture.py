"""One unattended TEST startup operation. No public fixture authorization."""
import json
import logging
import os
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.engine import make_url

from hypermesh_service.initial_benchmarks import fixture_terms, initial_drafts, register_initial, require_inputs, require_test
from hypermesh_service.lab_hosts import configured_network, transaction
from hypermesh_service.managed_lab_fixture import CLASSES, aliases
from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID
from hypermesh_service.startup_lease import database

ADMIN = "4d2bcb10-9115-5ffc-8c73-f4c6c5ac410b"
LOG = logging.getLogger(__name__)


def matching_revision(draft, items):
    from hypermesh_service.fleet_management import ModelRevision

    matches = [item for item in items if item.get("model_id") == draft["model_id"]]
    if not matches:
        return None
    item, = matches
    if any(item.get(key) != value for key, value in draft.items()):
        raise ValueError("Candidate mismatch")
    body = ModelRevision.model_validate(fixture_terms(item))
    require_inputs(body)
    if body.approval.task != "chat" or body.artifact is not None:
        raise ValueError("Expected a chat GGUF")
    if body.runtime == "vulkan" and body.approval.runtime_sha256 is not None:
        policies = json.loads(os.environ.get("HYPERMESH_NATIVE_VULKAN_POLICY", "{}"))
        policy = policies[body.classes[0]]
        if policy["runtime_sha256"] != body.approval.runtime_sha256:
            raise ValueError("Stale Vulkan runtime")
    return body


async def apply_candidate(scope, draft, items):
    try:
        body = matching_revision(draft, items)
        if body is None:
            return "missing-review"
        item = next(i for i in items if i.get("model_id") == body.model_id)
        previous = item.get("previous_revision_id")
        async with transaction(scope.tenant) as session:
            await register_initial(session, scope, body, startup_fixture=True,
                                   previous_id=UUID(previous) if previous else None)
            await native_catalog(session, scope.tenant, body)
        return "registered"
    except (KeyError, ValueError, TypeError, HTTPException):
        return "blocked"


async def reconcile_fixture(persist, url):
    from hypermesh_service.fleet_management import Scope

    if os.getenv("PLANE_TEST_BENCHMARK_ADMIN") != ADMIN or os.getenv("HYPERMESH_DEPLOYMENT_TIER") != "test":
        return
    scope = Scope(MARKETPLACE_TENANT_ID, configured_network(), ADMIN, None)
    try:
        require_test(scope)
        if not database(os.environ) == persist.engine.url == make_url(url):
            raise ValueError("Wrong database")
        targets = {CLASSES[name] for name in aliases()}
        raw = os.getenv("PLANE_TEST_REVIEWED_REVISIONS", "[]")
        items = json.loads(raw) if len(raw) <= 65536 else None
        if not isinstance(items, list) or len(items) > 20 or any(not isinstance(i, dict) for i in items):
            raise ValueError("Malformed revisions")
        if len({i["revision_id"] for i in items}) != len(items):
            raise ValueError("Duplicate revision")
    except (KeyError, ValueError, TypeError, HTTPException):
        LOG.warning("TEST benchmark fixture blocked")
        return
    for draft in initial_drafts():
        target = draft["classes"][0]
        if target in targets:
            result = await apply_candidate(scope, draft, items)
            LOG.info("TEST benchmark fixture %s %s", target, result)


async def native_catalog(session, tenant, body):
    """Keep native measurements separate from the signed container benchmark."""
    from sqlalchemy import select
    from hypermesh_service.benchmark_matrix import lock_catalog
    from hypermesh_service.models import HypermeshCatalogEntry as Catalog
    from hypermesh_service.strix_vulkan import VULKAN_HARDWARE_CLASSES, VULKAN_PROTOCOL

    hardware, = body.classes
    if hardware not in VULKAN_HARDWARE_CLASSES or body.runtime != "vulkan":
        return
    key = "native-" + body.model_id
    await lock_catalog(session, tenant, key)
    row = await session.scalar(select(Catalog).where(
        Catalog.tenant_id == tenant, Catalog.catalog_id == key).with_for_update())
    pins = dict(class_id=hardware, runtime=VULKAN_PROTOCOL, image_ref=None, file_hash=body.file_hash,
                origin="seed", admission_id=None, format="gguf", quant="Q4_K_M",
                advertised_context=body.context_tokens, size_bytes=body.size_bytes,
                onboarding_source_ref=body.source_ref, benchmark_revision=None)
    if row is None:
        session.add(Catalog(tenant_id=tenant, catalog_id=key, artifact_name=body.title,
                            certified=False, per_1k_token_cents=0, loaded_hour_min_cents=0, **pins))
    elif any(getattr(row, field) != value for field, value in pins.items()):
        raise HTTPException(409, "Native TEST Halo catalog differs from reviewed pins")
