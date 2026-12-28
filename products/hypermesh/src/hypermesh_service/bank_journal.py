"""Read one retained lease bank journal for Payment without provider I/O."""
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import BANK_JOURNAL, TRANSFER_JOURNAL
from hypermesh_service.private_data import database, result

router = APIRouter()


class Lookup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    billing_id: UUID


def read_journal(engine, tenant, billing, field):
    if not tenant.int or not billing.int:
        raise HTTPException(422, "Tenant and billing record required")
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            db.execute(text("SET LOCAL statement_timeout='3000ms'"))
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"), {"tenant": str(tenant)})
            return db.scalar(text("""
                SELECT metadata->CAST(:field AS text)
                FROM billing_records
                WHERE tenant_id=:tenant AND id=:billing AND scope='lease'
                  AND jsonb_typeof(metadata->CAST(:field AS text))='object'
            """), {"tenant": tenant, "billing": billing, "field": field})
    except SQLAlchemyError:
        raise HTTPException(503, "Journal unavailable") from None


@router.post("/hypermesh/internal/payments/{tenant}/bank-journal")
def snapshot(tenant: UUID, body: Lookup, request: Request):
    engine = database(request, BANK_JOURNAL)
    journal = read_journal(engine, tenant, body.billing_id, "stripe_bank_payout")
    if journal is not None:
        plan = journal.get("plan")
        if plan is not None and (
            not isinstance(plan, dict) or plan.get("tenant_id") != str(tenant)
            or plan.get("billing_record_id") != str(body.billing_id)
            or plan.get("livemode") is not False
        ):
            raise HTTPException(409, "Bank journal scope requires reconciliation")
    return result(tenant_id=str(tenant), billing_id=str(body.billing_id), journal=journal)


def validate_transfer(transfer, tenant, billing):
    expected = {"tenant_id": str(tenant), "billing_record_id": str(billing)}
    conflict = HTTPException(409, "Transfer scope requires reconciliation")
    if not expected.items() <= transfer.items():
        raise conflict
    dispatch = transfer.get("owner_dispatch")
    if dispatch is None:
        return
    if not isinstance(dispatch, dict):
        raise conflict
    if "prepared" in dispatch:
        prepared = dispatch["prepared"]
        state = prepared.get("state") if isinstance(prepared, dict) else None
        if not isinstance(state, dict) or not expected.items() <= state.items():
            raise conflict


@router.post("/hypermesh/internal/payments/{tenant}/transfer-journal")
def transfer_snapshot(tenant: UUID, body: Lookup, request: Request):
    engine = database(request, TRANSFER_JOURNAL)
    journal = read_journal(engine, tenant, body.billing_id, "stripe_connect_transfer")
    if journal is not None:
        validate_transfer(journal, tenant, body.billing_id)
    return result(tenant_id=str(tenant), billing_id=str(body.billing_id), journal=journal)
