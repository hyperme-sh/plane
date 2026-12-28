"""Read one retained lease bank journal for Payment without provider I/O."""
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import BANK_JOURNAL
from hypermesh_service.private_data import database, result

router = APIRouter()


class Lookup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    billing_id: UUID


@router.post("/hypermesh/internal/payments/{tenant}/bank-journal")
def snapshot(tenant: UUID, body: Lookup, request: Request):
    engine = database(request, BANK_JOURNAL)
    if not tenant.int or not body.billing_id.int:
        raise HTTPException(422, "Tenant and billing record required")
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            db.execute(text("SET LOCAL statement_timeout='3000ms'"))
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"), {"tenant": str(tenant)})
            journal = db.scalar(text("""
                SELECT metadata->'stripe_bank_payout'
                FROM billing_records
                WHERE tenant_id=:tenant AND id=:billing AND scope='lease'
                  AND jsonb_typeof(metadata->'stripe_bank_payout')='object'
            """), {"tenant": tenant, "billing": body.billing_id})
    except SQLAlchemyError:
        raise HTTPException(503, "Bank journal unavailable") from None
    if journal is not None:
        plan = journal.get("plan")
        if plan is not None and (
            not isinstance(plan, dict) or plan.get("tenant_id") != str(tenant)
            or plan.get("billing_record_id") != str(body.billing_id)
            or plan.get("livemode") is not False
        ):
            raise HTTPException(409, "Bank journal scope requires reconciliation")
    return result(tenant_id=str(tenant), billing_id=str(body.billing_id), journal=journal)
