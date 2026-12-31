"""Read a USD lease charge without returning the frozen address or provider credentials."""
import re
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import USD_STATUS
from hypermesh_service.private_data import database, result

router = APIRouter()


class Lookup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    billing_record_id: UUID
    organization_id: UUID
    user_id: UUID
    subject: str = Field(min_length=1, max_length=512)


def project(row, tenant, body):
    if row is None:
        return None
    if (row["user_id"], row["org"], row["subject"]) != (body.user_id, str(body.organization_id), body.subject):
        raise HTTPException(403, "Payment belongs to another billing principal")
    context = row["context"]
    conflict = HTTPException(409, "Card attempt requires reconciliation")
    if row["attempt"] is not None:
        expected = dict(tenant_id=str(tenant), billing_record_id=str(body.billing_record_id),
                        organization_id=str(body.organization_id), user_id=str(body.user_id),
                        actor_sub=body.subject, payment_rail="fiat_usd", lease_id=row["lease"])
        if not row["lease"] or not isinstance(context, dict) or not expected.items() <= context.items():
            raise conflict
    intent = row["intent_id"]
    if intent is not None and not re.fullmatch(r"pi_[A-Za-z0-9]+", intent):
        raise conflict
    if row["intent_conflict"]:
        raise conflict
    if row["paid_at"] and (not row["intent_id"] or row["tax"] is None):
        raise conflict
    summary = dict(billing_record_id=str(body.billing_record_id), currency="usd", status=row["status"],
                   amount_cents=row["amount"], payment_intent_id=row["intent_id"])
    tax = row["tax"]
    if tax is not None:
        if not isinstance(tax, dict):
            raise conflict
        for key in ("tax_cents", "total_cents", "platform_fee_cents"):
            if key == "platform_fee_cents" and key not in tax:
                continue
            if type(tax.get(key)) is not int:
                raise conflict
            summary[key] = tax[key]
        if row["paid_at"]:
            summary["paid_total_cents"] = tax["total_cents"]
    return summary


@router.post("/hypermesh/internal/payments/{tenant}/usd-status")
def lookup(tenant: UUID, body: Lookup, request: Request):
    engine = database(request, USD_STATUS)
    if not all(v.int for v in (tenant, body.billing_record_id, body.organization_id, body.user_id)):
        raise HTTPException(422, "Billing identities required")
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            db.execute(text("SET LOCAL statement_timeout='3000ms'"))
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"), {"tenant": str(tenant)})
            row = db.execute(text("""
                SELECT b.user_id, b.status, b.amount, b.metadata->>'organization_id' AS org,
                       b.metadata->>'actor_sub' AS subject, b.metadata->>'lease_id' AS lease,
                       b.metadata->>'usd_paid_at' AS paid_at,
                       EXISTS (
                           SELECT 1 FROM jsonb_each_text(b.metadata) AS ref(name, value)
                           WHERE (ref.name='payment_intent_id' OR right(ref.name, length('_payment_intent_id'))='_payment_intent_id')
                             AND ref.value IS DISTINCT FROM a.intent_id
                       ) AS intent_conflict,
                       a.billing_record_id AS attempt, a.context, a.intent_id, a.tax
                FROM billing_records b LEFT JOIN payment_card_attempts a
                  ON a.tenant_id=b.tenant_id AND a.billing_record_id=b.id
                WHERE b.tenant_id=:tenant AND b.id=:billing AND b.scope='lease'
                  AND b.currency='usd' AND b.payment_type='fiat_usd'
            """), dict(tenant=tenant, billing=body.billing_record_id)).mappings().one_or_none()
    except SQLAlchemyError:
        raise HTTPException(503, "USD status unavailable") from None
    return result(tenant_id=str(tenant), **body.model_dump(mode="json"), payment=project(row, tenant, body))
