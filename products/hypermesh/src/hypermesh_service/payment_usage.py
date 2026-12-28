"""Record internal usage against a customer commitment in a single transaction."""
import json
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import USAGE
from hypermesh_service.private_data import database, result

router = APIRouter()


class Usage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject: str = Field(min_length=1, max_length=512, pattern=r"^\S+$")
    commitment_billing_record_id: UUID
    quantity: int = Field(strict=True, ge=1, le=1_000_000_000)
    identifier: str | None = Field(default=None, min_length=1, max_length=255)
    listing_id: UUID | None = None


def replay(db, params, metadata):
    # READ COMMITTED gives this second statement a fresh snapshot after
    # ON CONFLICT has waited for the winning transaction.
    row = db.execute(text("""
        SELECT id FROM billing_records
        WHERE tenant_id=:tenant AND metadata->>'usage_identifier'=:identifier
          AND scope='usage' AND status='recorded' AND payment_type='usage_meter'
          AND metadata=CAST(:metadata AS jsonb)
        FOR UPDATE
    """), dict(params, metadata=metadata)).scalar_one_or_none()
    if row is None:
        raise HTTPException(409, "Usage identifier already in use")
    return row


def record(db, tenant, body):
    params = dict(tenant=tenant, parent=body.commitment_billing_record_id, subject=body.subject,
                  identifier=body.identifier)
    parent = db.execute(text("""
        SELECT user_id, status, currency, price_id, customer_reference,
               subscription_reference, metadata FROM billing_records
        WHERE tenant_id=:tenant AND id=:parent AND scope='commitment'
          AND jsonb_typeof(metadata->'actor_sub')='string'
          AND metadata->>'actor_sub'=:subject FOR UPDATE
    """), params).mappings().one_or_none()
    if parent is None:
        raise HTTPException(404, "Commitment not found")
    facts = parent["metadata"]
    if (parent["status"] not in {"succeeded", "recorded"}
            or facts.get("failure_settled") or facts.get("stripe_refund_id")
            or facts.get("refunded_remainder_cents") is not None):
        raise HTTPException(400, "Commitment unavailable")
    metadata = dict(actor_sub=body.subject, quantity=body.quantity, usage_kind="internal_usage_event",
                    parent_billing_record_id=str(body.commitment_billing_record_id))
    if body.listing_id is not None:
        metadata["listing_id"] = str(body.listing_id)
    if body.identifier is not None:
        metadata["usage_identifier"] = body.identifier
    encoded = json.dumps(metadata)
    inserted = db.execute(text("""
        INSERT INTO billing_records (id, tenant_id, scope, actor, user_id, payment_type,
            currency, status, price_id, customer_reference, subscription_reference, metadata)
        VALUES (:id, :tenant, 'usage', 'user', :user_id, 'usage_meter', :currency, 'recorded',
                :price_id, :customer_reference, :subscription_reference, CAST(:metadata AS jsonb))
        ON CONFLICT (tenant_id, (metadata->>'usage_identifier'))
            WHERE metadata->>'usage_identifier' IS NOT NULL DO NOTHING
        RETURNING id
    """), dict(parent, tenant=tenant, id=uuid4(), metadata=encoded)).scalar_one_or_none()
    return inserted if inserted is not None else replay(db, params, encoded)


@router.post("/hypermesh/internal/payments/{tenant}/usage")
def usage(tenant: UUID, body: Usage, request: Request):
    engine = database(request, USAGE)
    if not tenant.int:
        raise HTTPException(422, "Tenant required")
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            db.execute(text("SET LOCAL statement_timeout='3000ms'"))
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"), {"tenant": str(tenant)})
            billing = record(db, tenant, body)
    except SQLAlchemyError:
        raise HTTPException(503, "Usage unavailable") from None
    return result(tenant_id=str(tenant), billing_record_id=str(billing), status="recorded",
                  **body.model_dump(mode="json"))
