"""Read-only TEST benchmark checks in the marketplace inventory transaction."""
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select

from hypermesh_service.fleet_reconciliation import automatic_for
from hypermesh_service.initial_benchmarks import reviewed_inputs
from hypermesh_service.managed_lab_fixture import CLASSES, TENANT, aliases
from hypermesh_service.models import FleetPlan, HypermeshCatalogEntry


def plan_state(session, item, hardware):
    revision = UUID(item["revision_id"])
    tenant = UUID(TENANT)
    catalog = session.scalar(select(HypermeshCatalogEntry).where(
        HypermeshCatalogEntry.tenant_id == tenant,
        HypermeshCatalogEntry.catalog_id == item["model_id"],
    ))
    if catalog is None or catalog.benchmark_revision is None:
        return "missing_revision"
    if catalog.class_id != hardware or catalog.benchmark_revision != revision:
        return "revision_mismatch"
    row = session.get(FleetPlan, (tenant, "hyperme.sh", revision))
    if not row or row.kind != "model" or row.owner_id is not None or row.terms != item:
        return "revision_mismatch"
    if row.cancelled_at:
        return "cancelled"
    plans = session.scalars(automatic_for(row).limit(2)).all()
    if not plans:
        return "missing_plan"
    if len(plans) != 1:
        return "multiple_plans"
    plan, = plans
    if plan.cancelled_at:
        return "cancelled"
    action = plan.terms.get("action") or {}
    if (plan.terms.get("automatic_class") != hardware or action.get("kind") != "benchmark"
            or action.get("bundle") != item["automatic_bundle"]):
        return "plan_mismatch"
    return "current"


def benchmark_inventory(session):
    declared = {CLASSES[name] for name in aliases()}
    try:
        items = reviewed_inputs()
    except HTTPException:
        # Never print a validation error, verifier pin or model configuration.
        return {hardware: "invalid_review" if hardware in declared else "undeclared"
                for hardware in CLASSES.values()}
    results = {}
    for hardware in CLASSES.values():
        matches = [item for item in items if item["classes"] == [hardware]]
        if hardware not in declared:
            state = "undeclared"
        elif not matches:
            state = "missing_review"
        else:
            states = [plan_state(session, item, hardware) for item in matches]
            state = next((value for value in states if value != "current"), "current")
        results[hardware] = state
    return results
