"""Read retained refund evidence from one lease billing record."""
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import REFUND_JOURNAL
from hypermesh_service.private_data import database, result

router = APIRouter()


class Lookup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    billing_id: UUID


def validate_scope(journal, tenant, billing):
    expected = {"tenant_id": str(tenant), "billing_record_id": str(billing)}
    transfer = journal["transfer"]
    late = journal["late_refund"]
    conflict = HTTPException(409, "Refund journal scope requires reconciliation")
    if transfer is not None and (not isinstance(transfer, dict) or not expected.items() <= transfer.items()):
        raise conflict
    if late is not None and not isinstance(late, dict):
        raise conflict
    # Frozen dispatch plans and later corrections can carry their own IDs.
    pending = [journal]
    while pending:
        value = pending.pop()
        if isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, dict):
            if any(key in value and value[key] != wanted for key, wanted in expected.items()):
                raise conflict
            if "owner_dispatch" in value and value["owner_dispatch"] is not None:
                dispatch = value["owner_dispatch"]
                scope = dispatch.get("scope") if isinstance(dispatch, dict) else None
                if not isinstance(scope, dict) or not expected.items() <= scope.items():
                    raise conflict
            pending.extend(value.values())


@router.post("/hypermesh/internal/payments/{tenant}/refund-journal")
def snapshot(tenant: UUID, body: Lookup, request: Request):
    engine = database(request, REFUND_JOURNAL)
    if not tenant.int or not body.billing_id.int:
        raise HTTPException(422, "Tenant and billing record required")
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            db.execute(text("SET LOCAL statement_timeout='3000ms'"))
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"), {"tenant": str(tenant)})
            row = db.execute(text("""
                SELECT status, metadata->'pending_refund' AS refund,
                       metadata->'stripe_late_refund' AS late_refund,
                       metadata->'stripe_connect_transfer' AS transfer
                FROM billing_records
                WHERE tenant_id=:tenant AND id=:billing AND scope='lease'
                  AND jsonb_typeof(metadata->'pending_refund')='object'
            """), {"tenant": tenant, "billing": body.billing_id}).mappings().one_or_none()
    except SQLAlchemyError:
        raise HTTPException(503, "Refund journal unavailable") from None
    journal = dict(row) if row is not None else None
    if journal is not None:
        validate_scope(journal, tenant, body.billing_id)
    return result(tenant_id=str(tenant), billing_id=str(body.billing_id), journal=journal)
