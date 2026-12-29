"""Read host payout summaries without exposing private dispatch data."""
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.bank_journal import validate_transfer
from hypermesh_service.data_credentials import PAYOUTS
from hypermesh_service.private_data import database, result

router = APIRouter()


class Page(BaseModel):
    model_config = ConfigDict(extra="forbid")
    host_org_id: UUID
    limit: int = Field(default=100, strict=True, ge=1, le=500)
    offset: int = Field(default=0, strict=True, ge=0, lt=2**63)


class Summary(BaseModel):
    model_config = ConfigDict(strict=True)
    lease_id: str = Field(min_length=1)
    amount_cents: int | None = None
    status: str | None = None
    transfer_id: str | None = None
    reversed_cents: int | None = None
    reversal_ids: list[str] | None = None
    attempts: int | None = None
    retry_at: str | None = None
    operator_required: bool | None = None
    platform_loss_cents: int | None = None
    error: str | None = None


def project(row, tenant, organization):
    transfer = row["transfer"]
    expected = dict(host_org_id=str(organization), tenant_id=str(tenant), billing_record_id=str(row["id"]))
    # Pre-dispatch failures may have only the organization and lease.
    if any(transfer.get(key, value) != value for key, value in expected.items()):
        raise HTTPException(409, "Payout scope requires reconciliation")
    if transfer.get("owner_dispatch") is not None:
        validate_transfer(transfer, tenant, row["id"])
    try:
        summary = Summary.model_validate(transfer)
    except ValueError:
        raise HTTPException(409, "Invalid payout summary") from None
    return dict(billing_record_id=str(row["id"]), **summary.model_dump())


@router.post("/hypermesh/internal/payments/{tenant}/payouts")
def payouts(tenant: UUID, body: Page, request: Request):
    engine = database(request, PAYOUTS)
    if not tenant.int or not body.host_org_id.int:
        raise HTTPException(422, "Tenant and host organization required")
    params = dict(tenant=tenant, org=str(body.host_org_id), limit=body.limit, offset=body.offset)
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            db.execute(text("SET LOCAL statement_timeout='3000ms'"))
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"), {"tenant": str(tenant)})
            rows = db.execute(text("""
                SELECT id, metadata->'stripe_connect_transfer' AS transfer
                FROM billing_records
                WHERE tenant_id=:tenant AND metadata->'stripe_connect_transfer'->>'host_org_id'=:org
                ORDER BY id LIMIT :limit OFFSET :offset
            """), params).mappings().all()
    except SQLAlchemyError:
        raise HTTPException(503, "Payout list unavailable") from None
    return result(tenant_id=str(tenant), host_org_id=params["org"], limit=body.limit, offset=body.offset,
                  items=[project(row, tenant, body.host_org_id) for row in rows])
