"""Recover derived TEST work only from network-admin opt-ins retained by Plane."""
import logging
import os
from datetime import UTC, datetime
from uuid import uuid4

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select

from hypermesh_service.lab_hosts import configured_network, transaction
from hypermesh_service.models import FleetPlan, HypermeshCatalogEntry as Catalog, HypermeshHardwareClass
from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID


def approved_model(row):
    from hypermesh_service.fleet_management import ModelRevision
    if row.kind != "model" or row.owner_id is not None or row.cancelled_at or not row.subject:
        return None
    try:
        model = ModelRevision.model_validate(row.terms)
    except (ValidationError, HTTPException):
        return None
    return model if model.automatic_bundle and model.revision_id == row.id else None


def automatic_for(row):
    return select(FleetPlan).where(
        FleetPlan.tenant_id == row.tenant_id, FleetPlan.network == row.network,
        FleetPlan.owner_id.is_(None), FleetPlan.kind == "benchmark",
        FleetPlan.terms["automatic_class"].as_string().is_not(None),
        FleetPlan.terms["action"]["revision_id"].as_string() == str(row.id),
    )


async def ensure_plan(session, row, model):
    """Caller holds the revision lock. A cancelled plan is a durable opt-out."""
    from hypermesh_service.fleet_management import Benchmark, Scope, new_plan
    if await session.scalar(automatic_for(row).limit(1)) is not None:
        return
    action = Benchmark(kind="benchmark", revision_id=row.id, bundle=model.automatic_bundle)
    new_plan(session, Scope(row.tenant_id, row.network, row.subject, None), uuid4(), "benchmark",
             {"automatic_class": model.classes[0], "action": action.model_dump(mode="json")},
             datetime.now(UTC))


async def recover(session, row):
    from hypermesh_service.benchmark_matrix import draft
    from hypermesh_service.fleet_management import Scope, lock_request
    model = approved_model(row)
    if model is None:
        return
    scope = Scope(row.tenant_id, row.network, row.subject, None)
    await lock_request(session, scope, row.id)
    # Use the same catalog lock as draft before deciding whether a pointer is missing.
    from hypermesh_service.benchmark_matrix import lock_catalog
    await lock_catalog(session, row.tenant_id, model.model_id)
    entry = await session.scalar(select(Catalog).where(
        Catalog.tenant_id == row.tenant_id, Catalog.catalog_id == model.model_id))
    if entry and entry.benchmark_revision:
        if entry.benchmark_revision != row.id:
            return
    else:
        # Do not replay an older approval over a later revision or a cancellation.
        newer = select(FleetPlan.id).where(
            FleetPlan.tenant_id == row.tenant_id, FleetPlan.network == row.network,
            FleetPlan.kind == "model", FleetPlan.id != row.id, FleetPlan.created_at >= row.created_at,
            FleetPlan.terms["model_id"].as_string() == model.model_id,
        )
        if await session.scalar(newer.limit(1)) or await session.scalar(
                automatic_for(row).where(FleetPlan.cancelled_at.is_not(None)).limit(1)):
            return
        if not await session.scalar(select(HypermeshHardwareClass.class_id).where(
                HypermeshHardwareClass.tenant_id == row.tenant_id,
                HypermeshHardwareClass.class_id == model.classes[0])):
            return
        await draft(session, row.tenant_id, model)
    await ensure_plan(session, row, model)


async def restore_test_plans():
    if os.getenv("HYPERMESH_DEPLOYMENT_TIER") != "test":
        return
    tenant, network = MARKETPLACE_TENANT_ID, configured_network()
    async with transaction(tenant) as session:
        ids = (await session.scalars(select(FleetPlan.id).where(
            FleetPlan.tenant_id == tenant, FleetPlan.network == network,
            FleetPlan.kind == "model", FleetPlan.owner_id.is_(None),
            FleetPlan.terms["automatic_bundle"].as_string().is_not(None),
        ))).all()
    for key in ids:
        try:
            async with transaction(tenant) as session:
                row = await session.get(FleetPlan, (tenant, network, key))
                if row:
                    await recover(session, row)
        except HTTPException as exc:
            logging.getLogger(__name__).warning("Automatic revision %s unavailable (HTTP %s)", key, exc.status_code)
