"""Internal owner interface for payment provider; credential plus tenant required."""

from __future__ import annotations

import logging
import uuid
from dataclasses import asdict

from controlplane_api.config import settings
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from hypermesh_service import billing_repository as repo
from hypermesh_service.domain.models import LeaseStatus
from hypermesh_service.internal_auth import require_internal_settle
from hypermesh_service.tenant import require_tenant_id

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/hypermesh/internal/billing", include_in_schema=False)


class DeliveryRead(BaseModel):
    model_config = {"extra": "forbid"}
    billing_record_id: uuid.UUID
    lease_id: uuid.UUID | None = None


class LeaseCommand(BaseModel):
    model_config = {"extra": "forbid"}
    lease_id: uuid.UUID


class AllocationCommand(LeaseCommand):
    gross_cents: int = Field(ge=0)


class PayoutRead(BaseModel):
    model_config = {"extra": "forbid"}
    billing_ids: list[uuid.UUID] = Field(max_length=500)


def context(request: Request):
    require_internal_settle(request)
    tenant_id = require_tenant_id(request)
    engine = getattr(request.app.state, "hm_billing_engine", None)
    if engine is None:
        raise HTTPException(status_code=503, detail="Owner billing storage unavailable")
    return engine, tenant_id


@router.post("/delivery")
def delivery(request: Request, body: DeliveryRead):
    engine, tenant_id = context(request)
    evidence = repo.load_lease_delivery(
        engine,
        tenant_id,
        billing_record_id=body.billing_record_id,
        lease_id=body.lease_id,
    )
    if evidence is None:
        return None
    return {**asdict(evidence), "start_ready": start_ready(request, tenant_id, evidence)}


def start_ready(request: Request, tenant_id: uuid.UUID, evidence) -> bool | None:
    """Would payment start this lease now?

    Asked for an offered lease or its unstarted payment reservation. Placement inputs are reloaded from
    persist first, so a replica that did not create the lease still answers
    from current rows. None means readiness could not be determined, and
    payment provider then falls back to its strict check.
    """

    if evidence.lease_status not in ("offered", "paid") or evidence.activated_at is not None:
        return None
    store = getattr(request.app.state, "hm_store", None)
    if store is None:
        return None
    from hypermesh_service.leases import lease_payable_before_start

    try:
        store.reload_host_eligibility(tenant_id)
        store.reload_device_health(tenant_id)
        lease = store.leases_for(tenant_id).get(evidence.lease_id)
        if lease is None or lease.status not in (LeaseStatus.OFFERED, LeaseStatus.PAID) or lease.activated_at is not None:
            return None
        return lease_payable_before_start(store, lease.model_copy(update={"status": LeaseStatus.OFFERED}))
    except Exception:
        logger.exception("lease start readiness unavailable for lease %s", evidence.lease_id)
        return None








@router.post("/mark-refunded")
def mark_refunded(request: Request, body: LeaseCommand):
    engine, tenant_id = context(request)
    repo.mark_lease_refunded(engine, tenant_id, body.lease_id)
    refresh(request, tenant_id)
    return {"received": True}




@router.post("/lease")
def lease(request: Request, body: LeaseCommand):
    engine, tenant_id = context(request)
    evidence = repo.delivery_by_lease(engine, tenant_id, body.lease_id)
    return asdict(evidence) if evidence else None


def refresh(request: Request, tenant_id: uuid.UUID) -> None:
    store = getattr(request.app.state, "hm_store", None)
    if store is not None:
        store.reload_billing_state(tenant_id)


def configure_billing_engine(app, *, engine=None) -> None:
    """Reuse Plane's primary pool, or create a bounded billing-only pool."""
    from hypermesh_service.database_budget import pool_options

    app.state.hm_billing_engine = engine if engine is not None else create_engine(
        make_url(settings.database_url).set(drivername="postgresql+psycopg"),
        pool_pre_ping=True, **pool_options(1),
    )


@router.post("/claim-payment")
def claim_payment(request: Request, body: DeliveryRead):
    engine, tenant_id = context(request)
    if body.lease_id is None:
        raise HTTPException(422, "Lease id is required")
    return repo.claim_payment_host(engine, tenant_id, body.billing_record_id, body.lease_id)


@router.post("/release-payment")
def release_payment(request: Request, body: DeliveryRead):
    engine, tenant_id = context(request)
    if body.lease_id is None:
        raise HTTPException(422, "Lease id is required")
    return repo.claim_payment_host(engine, tenant_id, body.billing_record_id, body.lease_id, release=True)


class SettledRefundCorrection(BaseModel):
    model_config = {"extra": "forbid"}
    lease_id: uuid.UUID
    billing_record_id: uuid.UUID
    host_org_id: uuid.UUID
    operation_id: uuid.UUID
    expected_gross_cents: int = Field(strict=True, gt=0)
    expected_reserved_cents: int = Field(strict=True, gt=0)


@router.post("/refund-notice")
def refund_correction(request: Request, body: SettledRefundCorrection):
    engine, tenant_id = context(request)
    result = repo.correct_settled_refund(engine, tenant_id, **body.model_dump())
    refresh(request, tenant_id)
    return result
