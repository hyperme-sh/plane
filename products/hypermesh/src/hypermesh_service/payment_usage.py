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
    # A tenant identifier spans different commitments. Serialize it before
    # reading so a concurrent request observes the first writer's commit.
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
               {"key": f"payment-usage:{params['tenant']}:{params['identifier']}"})
    rows = db.execute(text("""
        SELECT id, metadata, scope, payment_type, status FROM billing_records
        WHERE tenant_id=:tenant AND metadata->>'usage_identifier'=:identifier
        LIMIT 2 FOR UPDATE
    """), params).mappings().all()
    if not rows:
        return None
    row = rows[0]
    if (len(rows) != 1 or row["scope"] != "usage" or row["status"] != "recorded"
            or row["payment_type"] != "usage_meter" or row["metadata"] != metadata):
        raise HTTPException(409, "Usage identifier already in use")
    return row["id"]


def record(db, tenant, body):
    params = dict(tenant=tenant, parent=body.commitment_billing_record_id, subject=body.subject,
                  identifier=body.identifier)
    parent = db.execute(text("""
        SELECT user_id, status, scope, currency, price_id, customer_reference,
               subscription_reference, metadata FROM billing_records
        WHERE tenant_id=:tenant AND id=:parent AND jsonb_typeof(metadata->'actor_sub')='string'
          AND metadata->>'actor_sub'=:subject FOR UPDATE
    """), params).mappings().one_or_none()
    if parent is None:
        raise HTTPException(404, "Commitment not found")
    facts = parent["metadata"]
    if (parent["scope"] == "usage" or parent["status"] not in {"succeeded", "recorded"}
            or facts.get("failure_settled") or facts.get("stripe_refund_id")
            or facts.get("refunded_remainder_cents") is not None):
        raise HTTPException(400, "Commitment unavailable")
    metadata = dict(actor_sub=body.subject, quantity=body.quantity, usage_kind="internal_usage_event",
                    parent_billing_record_id=str(body.commitment_billing_record_id))
    if body.listing_id is not None:
        metadata["listing_id"] = str(body.listing_id)
    if body.identifier is not None:
        metadata["usage_identifier"] = body.identifier
        existing = replay(db, params, metadata)
        if existing is not None:
            return existing
    identifier = uuid4()
    db.execute(text("""
        INSERT INTO billing_records (id, tenant_id, scope, actor, user_id, payment_type,
            currency, status, price_id, customer_reference, subscription_reference, metadata)
        VALUES (:id, :tenant, 'usage', 'user', :user_id, 'usage_meter', :currency, 'recorded',
                :price_id, :customer_reference, :subscription_reference, CAST(:metadata AS jsonb))
    """), dict(parent, tenant=tenant, id=identifier, metadata=json.dumps(metadata)))
    return identifier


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
