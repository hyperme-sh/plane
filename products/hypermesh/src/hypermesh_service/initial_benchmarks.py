"""Manifest-reviewed TEST bootstrap. No approvals are inferred from catalog data."""
import json
import os
from uuid import UUID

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


def fixture_terms(item):
    """Separate TEST deployment metadata from the public model contract."""
    terms = dict(item)
    if "previous_revision_id" in terms:
        previous = terms.pop("previous_revision_id")
        if (not isinstance(previous, str) or str(UUID(previous)) != previous
                or previous == terms.get("revision_id") or terms.get("runtime") != "nvidia"):
            raise ValueError("Invalid Jetson predecessor")
    return terms


def reviewed_inputs():
    """Parse reviewed inputs without treating drafts as approvals."""
    from hypermesh_service.fleet_management import ModelRevision
    try:
        raw = os.getenv("PLANE_TEST_REVIEWED_REVISIONS", "[]")
        if len(raw) > 65536:
            raise ValueError
        items = json.loads(raw)
        if not isinstance(items, list) or len(items) > 20 or any(not isinstance(i, dict) for i in items):
            raise ValueError
        models = [ModelRevision.model_validate(fixture_terms(item)) for item in items]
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
    from hypermesh_service.strix_vulkan import HALO_CLASSES

    llama = dict(title="Llama 3.1 8B Instruct Q4_K_M", source_ref=LLAMA_8B_SOURCE,
                 file_hash=LLAMA_8B_HASH, size_bytes=LLAMA_8B_SIZE_BYTES, context_tokens=16384)
    return [
        *[dict(llama, model_id=model, classes=[target], runtime="nvidia", runtime_image=SEEDED_LLAMA_RUNTIME)
          for model, target in ((CATALOG_LLAMA_8B, "agx-large"), (CATALOG_LLAMA_8B_NX, "nx-volume"))],
        dict(llama, model_id="llama-3.1-8b-q4-metal", classes=["apple-silicon"], runtime="metal"),
        # The legacy Halo Qwen publisher fails the immutable source contract.
        *[dict(llama, model_id="llama-3.1-8b-q4-" + target, classes=[target], runtime="vulkan")
          for target in HALO_CLASSES.values()],
    ]


def candidates():
    return {"verifier_pins": enrolled_pins(), "reviewed_revisions": reviewed_inputs(),
            "drafts": initial_drafts()}


def runtime_update(previous, body, subject):
    if (previous is None or previous.kind != "model" or previous.owner_id is not None
            or previous.subject != subject or previous.cancelled_at or body.runtime != "nvidia"):
        return False
    terms = body.model_dump(mode="json")
    old = previous.terms
    digest = (old.get("approval") or {}).get("runtime_sha256")
    if not digest or digest == body.approval.runtime_sha256:
        return False
    terms["revision_id"] = str(previous.id)
    terms["approval"]["runtime_sha256"] = digest
    return old == terms


async def require_runtime_update(session, scope, body, previous_id):
    from hypermesh_service.fleet_reconciliation import automatic_for

    previous = await session.get(FleetPlan, (scope.tenant, scope.network, previous_id), with_for_update=True)
    if not runtime_update(previous, body, scope.subject):
        raise HTTPException(409, "Expected the current fixture model with only a runtime change")
    plans = (await session.scalars(automatic_for(previous).limit(2).with_for_update())).all()
    if (len(plans) != 1 or plans[0].cancelled_at or plans[0].subject != scope.subject
            or plans[0].terms["automatic_class"] != body.classes[0]
            or plans[0].terms["action"]["bundle"] != body.automatic_bundle):
        raise HTTPException(409, "Expected an active predecessor plan")
    if await session.get(FleetPlan, (scope.tenant, scope.network, body.revision_id)):
        raise HTTPException(409, "Cannot reactivate a historical revision")


async def register_initial(session, scope, body, *, previous_id=None, startup_fixture=False):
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
    current = entry.benchmark_revision if entry else None
    # Only a matched startup draft may discover the live predecessor. It can
    # be either pinned build during rollout. Keep the history guard on replay.
    if startup_fixture and body.runtime == "nvidia" and body.approval.runtime_sha256 is None and current:
        require_test(scope)
        if current != body.revision_id:
            await require_runtime_update(session, scope, body, current)
    elif previous_id is not None and current is not None:
        # Only the startup fixture supplies a reviewed predecessor. Replays
        # validate the active model and plan below without drafting again.
        require_test(scope)
        if current == previous_id:
            await require_runtime_update(session, scope, body, previous_id)
        elif current != body.revision_id:
            raise HTTPException(409, "Unexpected current TEST revision")
    elif await session.scalar(history.limit(1)) is not None or (current and current != body.revision_id):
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
