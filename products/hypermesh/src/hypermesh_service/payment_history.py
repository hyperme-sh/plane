"""Read-only, customer-scoped billing records for Payment."""
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import HISTORY
from hypermesh_service.private_data import database, result

router = APIRouter()
_SCOPE = """ FROM billing_records
    WHERE tenant_id=:tenant AND jsonb_typeof(metadata->'actor_sub')='string'
    AND metadata->>'actor_sub'=:subject"""
_COLUMNS = """SELECT id, tenant_id, scope, status, amount, currency, payment_type,
    created_at, metadata"""


class History(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    subject: str = Field(min_length=1, max_length=512, pattern=r"^\S+$")
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0, lt=2**63)


def project(row, tenant, subject):
    meta = row["metadata"]
    if row["tenant_id"] != tenant or meta.get("actor_sub") != subject:
        raise HTTPException(503, "Inconsistent billing scope")
    # Expose capture facts without provider IDs, addresses or arbitrary metadata.
    capture = None
    payable = meta.get("stripe_tax_payable")
    if (isinstance(payable, dict) and meta.get("stripe_charge_id")
            and payable.get("revision_id") and payable["revision_id"] == meta.get("stripe_tax_capture_revision")):
        capture = {k: payable.get(k) for k in ("policy_version", "subtotal_cents", "tax_cents", "total_cents")}
        capture.update(posted_at=meta.get("stripe_tax_capture_posted_at"),
                       paid=meta.get("stripe_checkout_paid_total_cents"))
        if (not isinstance(capture["policy_version"], str) or len(capture["policy_version"]) > 128
                or any(type(v) is not int for k, v in capture.items() if k != "policy_version")):
            capture = None
    return dict(id=str(row["id"]), scope=row["scope"], status=row["status"], amount=row["amount"],
                currency=row["currency"], payment_type=row["payment_type"], created_at=row["created_at"].isoformat(),
                stablecoin=meta.get("payment_rail") == "stripe_stablecoin", capture=capture)


@router.post("/hypermesh/internal/payments/{tenant}/history")
def history(tenant: UUID, body: History, request: Request, billing_id: UUID | None = None):
    engine = database(request, HISTORY)
    if not tenant.int or (billing_id is not None and (body.limit != 50 or body.offset)):
        raise HTTPException(422, "Invalid history scope")
    params = dict(tenant=tenant, subject=body.subject)
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            db.execute(text("SET LOCAL statement_timeout='3000ms'"))
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"), {"tenant": str(tenant)})
            if billing_id is not None:
                rows = db.execute(text(_COLUMNS + _SCOPE + " AND id=:billing"),
                                  dict(params, billing=billing_id)).mappings().all()
                total = len(rows)
            else:
                total = db.scalar(text("SELECT count(*)" + _SCOPE), params)
                rows = db.execute(text(_COLUMNS + _SCOPE + """
                    ORDER BY created_at DESC, id LIMIT :limit OFFSET :offset"""),
                    dict(params, limit=body.limit, offset=body.offset)).mappings().all()
            return result(tenant_id=str(tenant), subject=body.subject, total=total,
                          items=[project(r, tenant, body.subject) for r in rows])
    except SQLAlchemyError:
        raise HTTPException(503, "Billing history unavailable") from None
