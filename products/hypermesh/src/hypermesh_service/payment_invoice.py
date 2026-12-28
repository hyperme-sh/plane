"""Read the minimal invoice entitlement projection for Payment."""
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import INVOICE_READ
from hypermesh_service.private_data import database, result

router = APIRouter()


class Invoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    billing_id: UUID


@router.post("/hypermesh/internal/payments/{tenant}/invoice")
def entitlement(tenant: UUID, body: Invoice, request: Request):
    engine = database(request, INVOICE_READ)
    if not tenant.int or not body.billing_id.int:
        raise HTTPException(422, "Tenant and billing record required")
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            db.execute(text("SET LOCAL statement_timeout='3000ms'"))
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"), {"tenant": str(tenant)})
            row = db.execute(text("""
                SELECT eligible, CASE WHEN eligible THEN user_id::text END AS user_id
                FROM (
                    SELECT user_id, scope='invoice' AND payment_type='stripe_invoice'
                        AND status='succeeded' AS eligible
                    FROM billing_records WHERE tenant_id=:tenant AND id=:billing
                ) AS invoice
            """), {"tenant": tenant, "billing": body.billing_id}).mappings().one_or_none()
    except SQLAlchemyError:
        raise HTTPException(503, "Invoice entitlement unavailable") from None
    return result(tenant_id=str(tenant), billing_id=str(body.billing_id),
                  entitlement=dict(row) if row is not None else None)
