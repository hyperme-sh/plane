"""Tenant-scoped billing evidence for Payment lease reconciliation."""
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import LEASE_READ
from hypermesh_service.private_data import database, result

router = APIRouter()


class Lookup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lease_id: UUID


def validate_bindings(lease, meta, allocated):
    if not isinstance(meta, dict):
        raise HTTPException(409, "Lease payment conflict")
    deposit = meta.get("stripe_deposit")
    if deposit is not None and not isinstance(deposit, dict):
        raise HTTPException(409, "Lease payment conflict")
    bindings = (allocated, meta.get("lease_id"), meta.get("usdc_create_request_id"), (deposit or {}).get("lease_id"))
    if any(v is not None and str(v) != str(lease) for v in bindings):
        raise HTTPException(409, "Lease payment conflict")


def evidence(db, tenant, lease):
    # Allocation and historical metadata must agree in the same snapshot.
    rows = db.execute(text("""
        SELECT b.id, b.status, b.amount, b.currency, b.payment_type, b.metadata,
               a.lease_id AS allocated
        FROM billing_records b LEFT JOIN payment_allocations a
          ON a.tenant_id=b.tenant_id AND a.billing_record_id=b.id
        WHERE b.tenant_id=:tenant AND b.scope='lease'
          AND (a.lease_id=:lease_uuid
               OR b.metadata->>'lease_id'=:lease
               OR b.metadata->>'usdc_create_request_id'=:lease
               OR b.metadata->'stripe_deposit'->>'lease_id'=:lease)
        LIMIT 2
    """), {"tenant": tenant, "lease": str(lease), "lease_uuid": lease}).mappings().all()
    if not rows:
        return None
    row = rows[0]
    meta = row["metadata"]
    if len(rows) != 1:
        raise HTTPException(409, "Lease payment conflict")
    validate_bindings(lease, meta, row["allocated"])
    failures = []
    if row["payment_type"] == "fiat_usd":
        if row["status"] == "failed":
            failures.append("funding_failed")
        for key, code in (("stripe_tax_recording", "tax_failed"),
                          ("stripe_refund_recovery", "refund_failed"),
                          ("stripe_connect_transfer", "payout_failed")):
            state = meta.get(key)
            if isinstance(state, dict) and state.get("status") in ("platform_loss", "reconciliation_required"):
                failures.append(code)
    actor = meta.get("actor_sub")
    paid = meta.get("usd_paid_at") if row["currency"] == "usd" else None
    if any(v is not None and not isinstance(v, str) for v in (actor, paid)):
        raise HTTPException(409, "Lease payment conflict")
    return dict(billing_record_id=str(row["id"]), status=row["status"], currency=row["currency"],
                amount_cents=row["amount"], actor_sub=actor, paid_at=paid,
                test_credit_available=meta.get("test_credit_available") is True,
                provider_failures=sorted(failures))


@router.post("/hypermesh/internal/payments/{tenant}/lease")
def lookup(tenant: UUID, body: Lookup, request: Request):
    engine = database(request, LEASE_READ)
    if not tenant.int or not body.lease_id.int:
        raise HTTPException(422, "Tenant and lease required")
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            db.execute(text("SET LOCAL statement_timeout='3000ms'"))
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"), {"tenant": str(tenant)})
            payment = evidence(db, tenant, body.lease_id)
    except SQLAlchemyError:
        raise HTTPException(503, "Lease payment unavailable") from None
    return result(tenant_id=str(tenant), lease_id=str(body.lease_id), payment=payment)
