"""Run a USD billing change and its replay receipt in one Plane transaction."""
from collections.abc import Callable
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Connection, Engine, text


class EventIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    event_id: str = Field(max_length=255, pattern="^evt_", strict=True)
    payload_sha256: str = Field(pattern="^[0-9a-f]{64}$", strict=True)


def apply_event(
    engine: Engine,
    tenant: UUID,
    event: EventIdentity,
    change: Callable[[Connection], UUID],
    *,
    expected_bill: UUID | None = None,
) -> tuple[UUID, bool]:
    """Return the bill and replay flag. Invoices resolve their bill inside change."""
    params = dict(tenant=str(tenant), **event.model_dump())
    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), params)
        # Serialize before the billing change, including when no receipt exists yet.
        db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                   {"key": f"payment-stripe-event:{tenant}:{event.event_id}"})
        previous = db.execute(text("""
            SELECT payload_sha256, billing_record_id FROM payment_usd_events
            WHERE tenant_id=:tenant AND event_id=:event_id
        """), params).one_or_none()
        if previous is not None:
            digest, bill = previous
            if digest != event.payload_sha256 or (expected_bill is not None and expected_bill != bill):
                raise HTTPException(409, "Conflicting Stripe event replay")
            return bill, True

        bill = change(db)
        if expected_bill is not None and expected_bill != bill:
            raise HTTPException(409, "Card billing record changed")
        db.execute(text("""
            INSERT INTO payment_usd_events (tenant_id, event_id, payload_sha256, billing_record_id)
            VALUES (:tenant, :event_id, :payload_sha256, :bill)
        """), dict(params, bill=bill))
        return bill, False
