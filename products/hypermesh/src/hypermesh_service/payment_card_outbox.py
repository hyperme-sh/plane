"""Stage a settled card notification on the billing transaction."""
from uuid import NAMESPACE_URL, UUID, uuid5

from controlplane_api.event_types import PAYMENT_SUCCEEDED_V3
from controlplane_events.envelope import ControlPlaneEventEnvelope
from controlplane_events.outbox import enqueue
from controlplane_events.payloads.payment_events import PaymentSucceededPayload
from fastapi import HTTPException
from sqlalchemy import Connection, text

from hypermesh_service.payment_card_attempt import _capture_binding


def enqueue_card_success(db: Connection, tenant: UUID, billing: UUID, attempt: dict) -> UUID:
    """Use Payment's existing identity. The authorized settlement caller owns commit."""
    row = _capture_binding(db, tenant, billing, attempt)
    meta = row["metadata"]
    references = [value for key, value in meta.items()
                  if key == "payment_intent_id" or key.endswith("_payment_intent_id")]
    if (row["status"] != "succeeded" or not meta.get("stripe_charge_id")
            or not references or any(value != attempt["intent_id"] for value in references)
            or meta.get("stripe_livemode") is not attempt["livemode"]
            or meta.get("stripe_card_tax") != attempt["tax"]):
        raise HTTPException(409, "Card settlement does not match the frozen attempt")
    kind = PAYMENT_SUCCEEDED_V3
    identifier = uuid5(NAMESPACE_URL, f"payment-service:{tenant}:{billing}:{kind}")
    payload = PaymentSucceededPayload(
        tenant_id=tenant, billing_record_id=billing, user_id=row["user_id"],
        processor_reference=attempt["intent_id"], amount_cents=row["amount"], currency="usd",
    )
    envelope = ControlPlaneEventEnvelope(
        service="payment-service", tenant_id=tenant, event_type=kind,
        correlation_id=str(billing), payload=payload.to_envelope_payload(),
    )
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"),
               {"key": int.from_bytes(identifier.bytes[:8], "big", signed=True)})
    previous = db.scalar(text("SELECT envelope FROM service_outbox WHERE id=:id AND tenant_id=:tenant"),
                         dict(id=identifier, tenant=tenant))
    if previous is None:
        enqueue(db, envelope, event_id=identifier)
    else:
        prior = ControlPlaneEventEnvelope.model_validate(previous)
        if prior.model_dump(exclude={"occurred_at"}) != envelope.model_dump(exclude={"occurred_at"}):
            raise HTTPException(409, "Conflicting card success event")
    return identifier
