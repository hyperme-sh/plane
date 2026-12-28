"""Manifest-reviewed TEST bootstrap. No approvals are inferred from catalog data."""
import json
import os

from fastapi import HTTPException
from sqlalchemy import select

from hypermesh_service.benchmark_matrix import lock_catalog, verifier_key
from hypermesh_service.models import FleetPlan, HypermeshCatalogEntry as Catalog
from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID


def require_test(scope):
    if (os.getenv("HYPERMESH_DEPLOYMENT_TIER") != "test" or scope.network != "hyperme.sh"
            or scope.tenant != MARKETPLACE_TENANT_ID
            or os.getenv("PLANE_ORACLES_ASSIGNMENT_ENVIRONMENT") != "test"
            or os.getenv("PLANE_ORACLES_ASSIGNMENT_TENANT") != str(scope.tenant)):
        raise HTTPException(403, "Requires the TEST marketplace and assignment scope")


def enrolled_pins():
    pins = {}
    for algorithm in ("ES384", "Ed25519"):
        pin = os.getenv(f"PLANE_FLEET_{algorithm.upper()}_PUBLIC_KEY")
        try:
            verifier_key(algorithm, pin)
        except ValueError:
            continue
        pins[algorithm] = pin
    return pins


def require_inputs(body):
    approval = body.approval
    if (not body.automatic_bundle or not approval or "algorithm" not in approval.model_fields_set
            or enrolled_pins().get(approval.algorithm) != approval.verifier_public_key):
        raise HTTPException(422, "Select an explicit enrolled verifier and automatic bundle")


def reviewed_inputs():
    """Parse reviewed inputs without treating drafts as approvals."""
    from hypermesh_service.fleet_management import ModelRevision
    try:
        raw = os.getenv("PLANE_TEST_REVIEWED_REVISIONS", "[]")
        if len(raw) > 65536:
            raise ValueError
        items = json.loads(raw)
        if not isinstance(items, list) or len(items) > 20:
            raise ValueError
        models = [ModelRevision.model_validate(item) for item in items]
        for model in models:
            require_inputs(model)
        if (len({m.revision_id for m in models}) != len(models)
                or len({m.model_id for m in models}) != len(models)):
            raise ValueError
        return [model.model_dump(mode="json") for model in models]
    except (HTTPException, ValueError, TypeError):
        raise HTTPException(409, "Review TEST revision fixture and current verifier pins") from None


def initial_drafts():
    from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME
    from hypermesh_service.seed import (
        CATALOG_LLAMA_8B, CATALOG_LLAMA_8B_NX, LLAMA_8B_HASH, LLAMA_8B_SIZE_BYTES, LLAMA_8B_SOURCE,
    )
    from hypermesh_service.seed import HALO_VULKAN_SHA256, HALO_VULKAN_SOURCE
    from hypermesh_service.strix_vulkan import HALO_CLASSES

    llama = dict(title="Llama 3.1 8B Instruct Q4_K_M", source_ref=LLAMA_8B_SOURCE,
                 file_hash=LLAMA_8B_HASH, size_bytes=LLAMA_8B_SIZE_BYTES, context_tokens=16384)
    return [
        *[dict(llama, model_id=model, classes=[target], runtime="nvidia", runtime_image=SEEDED_LLAMA_RUNTIME)
          for model, target in ((CATALOG_LLAMA_8B, "agx-large"), (CATALOG_LLAMA_8B_NX, "nx-volume"))],
        dict(llama, model_id="llama-3.1-8b-q4-metal", classes=["apple-silicon"], runtime="metal"),
        *[dict(model_id="qwen3-coder-30b-a3b-q4-k-m-" + target, title="Qwen3 Coder 30B A3B Q4_K_M",
               classes=[target], source_ref=HALO_VULKAN_SOURCE, file_hash=HALO_VULKAN_SHA256,
               size_bytes=18_556_689_568, context_tokens=32768, runtime="vulkan")
          for target in HALO_CLASSES.values()],
    ]


def candidates():
    return {"verifier_pins": enrolled_pins(), "reviewed_revisions": reviewed_inputs(),
            "drafts": initial_drafts()}


async def register_initial(session, scope, body):
    from hypermesh_service.fleet_management import lock_request, register_model
    from hypermesh_service.fleet_reconciliation import automatic_for

    require_inputs(body)

    # Lock in the same order as normal registration. Bootstrap cannot supersede
    # a previous decision even when a rebuild retained only the revision history.
    await lock_request(session, scope, body.revision_id)
    await lock_catalog(session, scope.tenant, body.model_id)
    history = select(FleetPlan.id).where(
        FleetPlan.tenant_id == scope.tenant, FleetPlan.network == scope.network,
        FleetPlan.kind == "model", FleetPlan.terms["model_id"].as_string() == body.model_id,
        FleetPlan.id != body.revision_id,
    )
    entry = await session.scalar(select(Catalog).where(
        Catalog.tenant_id == scope.tenant, Catalog.catalog_id == body.model_id).with_for_update())
    if (await session.scalar(history.limit(1)) is not None
            or (entry and entry.benchmark_revision and entry.benchmark_revision != body.revision_id)):
        raise HTTPException(409, "Review existing revision history before changing models")

    row = await register_model(session, scope, body)
    await session.flush()
    revision = await session.scalar(select(Catalog.benchmark_revision).where(
        Catalog.tenant_id == scope.tenant, Catalog.catalog_id == body.model_id,
        Catalog.class_id == body.classes[0]))
    plans = (await session.scalars(automatic_for(row).limit(2).with_for_update())).all()
    if (revision != row.id or row.cancelled_at or len(plans) != 1 or plans[0].cancelled_at
            or plans[0].terms["automatic_class"] != body.classes[0]
            or plans[0].terms["action"]["bundle"] != body.automatic_bundle):
        raise HTTPException(409, "Current automatic plan unavailable or cancelled")
    return {"revision": row.terms, "plan_id": plans[0].id}
