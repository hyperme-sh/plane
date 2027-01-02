"""Commit a verified on-time capture and its delivery receipt together."""
from datetime import UTC, datetime
import json
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Engine, text

from hypermesh_service.payment_card_attempt import _capture_binding, record_capture_mode
from hypermesh_service.payment_card_mix import count_settlement
from hypermesh_service.payment_card_outbox import enqueue_card_success
from hypermesh_service.payment_usd_events import EventIdentity, apply_event


class CardCapture(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    intent_id: str = Field(pattern=r"^pi_[A-Za-z0-9_]+$", max_length=255)
    charge_id: str = Field(pattern=r"^ch_[A-Za-z0-9_]+$", max_length=255)
    livemode: bool
    amount_captured: int = Field(gt=0)
    created: int = Field(gt=0, lt=253402300800)
    address_matches: bool
    international: bool | None


def settle_card(engine: Engine, tenant: UUID, billing: UUID, event: EventIdentity,
                attempt: dict, capture: CardCapture) -> tuple[UUID, bool]:
    """Payment verifies provider evidence. Refund decisions stay with Payment."""
    def change(db):
        row = _capture_binding(db, tenant, billing, attempt)
        tax = attempt["tax"]
        expires = tax.get("expires_at")
        if (type(expires) is not int or capture.created > min(attempt["deadline"], expires)
                or not capture.address_matches or type(tax.get("total_cents")) is not int
                or capture.amount_captured != tax["total_cents"]):
            raise HTTPException(409, "Capture does not qualify for settlement")
        meta = row["metadata"]
        facts = dict(payment_intent_id=capture.intent_id, stripe_charge_id=capture.charge_id,
                     stripe_card_tax=tax, stripe_card_platform_id=attempt["platform_id"],
                     stripe_livemode=capture.livemode,
                     usd_paid_at=datetime.fromtimestamp(capture.created, UTC).isoformat())
        if meta.get("pending_refund"):
            raise HTTPException(409, "Refund pending")
        record_capture_mode(db, tenant, billing, attempt, intent_id=capture.intent_id,
                            livemode=capture.livemode)
        if row["status"] == "pending":
            if any(k in facts or k.endswith("_payment_intent_id") for k in meta):
                raise HTTPException(409, "Capture already bound")
            db.execute(text("""
                UPDATE billing_records SET status='succeeded', metadata=metadata || CAST(:facts AS jsonb)
                WHERE tenant_id=:tenant AND id=:billing
            """), dict(tenant=tenant, billing=billing, facts=json.dumps(facts)))
            count_settlement(db, livemode=capture.livemode, platform=attempt["platform_id"],
                             international=capture.international)
        elif row["status"] != "succeeded" or any(meta.get(k) != v for k, v in facts.items()):
            raise HTTPException(409, "Conflicting card settlement")
        enqueue_card_success(db, tenant, billing, attempt)
        return billing

    return apply_event(engine, tenant, event, change, expected_bill=billing)
