"""Read scoped ledger evidence for Payment without exposing transfer identifiers."""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import OBLIGATIONS_READ
from hypermesh_service.payment_lease import validate_bindings
from hypermesh_service.private_data import database, result

router = APIRouter()


class Lookup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    include_payout_rail: StrictBool = False
    payout_rail: Literal["usd", "usdc"] | None = None


def projection(row, include_payout_rail):
    if not include_payout_rail:
        row.pop("payout_rail")
    if not row.pop("matched"):
        raise HTTPException(409, "Obligation binding conflict")
    meta = row.pop("metadata")
    validate_bindings(row["lease_id"], meta, row.pop("allocated"))
    transfer = meta.get("stripe_connect_transfer")
    if transfer is None:
        transfer = {}
    if not isinstance(transfer, dict):
        raise HTTPException(503, "Invalid transfer evidence")
    identifier = transfer.get("transfer_id")
    amount = transfer.get("amount_cents", 0)
    reversed_cents = transfer.get("reversed_cents", 0)
    if ((identifier is not None and not isinstance(identifier, str))
            or type(amount) is not int or type(reversed_cents) is not int
            or not 0 <= reversed_cents <= amount):
        raise HTTPException(503, "Invalid transfer evidence")
    return dict(row, host_paid=bool(identifier) and reversed_cents < amount)


@router.post("/hypermesh/internal/payments/{tenant}/obligations")
def obligations(tenant: UUID, body: Lookup, request: Request):
    engine = database(request, OBLIGATIONS_READ)
    if not tenant.int:
        raise HTTPException(422, "Tenant required")
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            db.execute(text("SET LOCAL statement_timeout='3000ms'"))
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"), {"tenant": str(tenant)})
            rows = db.execute(text("""
                SELECT o.tenant_id::text, o.lease_id::text, o.host_org_id::text, o.kind, o.payout_rail,
                       o.host_wallet AS host_pubkey, o.gross_cents, o.take_bps, o.net_cents,
                       o.net_usdc_atoms, a.processing_fee_cents, a.platform_take_cents, a.refunded,
                       (a.billing_record_id=o.billing_record_id AND a.host_org_id=o.host_org_id
                        AND a.kind=o.kind AND a.host_wallet IS NOT DISTINCT FROM o.host_wallet
                        AND a.gross_cents=o.gross_cents AND a.take_bps=o.take_bps
                        AND a.payout_rail=o.payout_rail
                        AND CASE WHEN a.refunded THEN
                            r.billing_record_id=o.billing_record_id AND r.payout_rail=o.payout_rail
                            AND r.original_net_usdc_atoms IS NOT DISTINCT FROM a.net_usdc_atoms
                            AND b.status='refunded' AND b.amount=0 AND o.net_cents=0
                            AND (o.net_usdc_atoms IS NULL OR o.net_usdc_atoms=0)
                        ELSE r.lease_id IS NULL AND a.net_cents=o.net_cents
                            AND a.net_usdc_atoms IS NOT DISTINCT FROM o.net_usdc_atoms END
                        AND b.scope='lease') AS matched,
                       b.metadata, a.lease_id AS allocated
                FROM payment_obligations o LEFT JOIN payment_allocations a
                  ON a.tenant_id=o.tenant_id AND a.lease_id=o.lease_id
                LEFT JOIN payment_allocation_refunds r ON r.tenant_id=o.tenant_id AND r.lease_id=o.lease_id
                LEFT JOIN billing_records b ON b.tenant_id=o.tenant_id AND b.id=o.billing_record_id
                WHERE o.tenant_id=:tenant
                  -- Check both sides so a mismatched allocation cannot look like an empty rail.
                  AND (CAST(:rail AS text) IS NULL OR o.payout_rail=:rail
                       OR a.payout_rail=:rail OR r.payout_rail=:rail)
                ORDER BY o.observed_at,o.lease_id
            """), {"tenant": tenant, "rail": body.payout_rail}).mappings()
            items = [projection(dict(row), body.include_payout_rail) for row in rows]
    except SQLAlchemyError:
        raise HTTPException(503, "Obligation read unavailable") from None
    if body.payout_rail is not None:
        return result(tenant_id=str(tenant), payout_rail=body.payout_rail, items=items)
    return result(tenant_id=str(tenant), items=items)
