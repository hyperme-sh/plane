"""Durable Events HTTP intake, independent of Plane's own event handlers."""
import os

from controlplane_events.contracts import validate_event_envelope
from controlplane_events.http_consumer import producer_owns_event
from controlplane_events.http_inbox import authenticated_delivery
from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from starlette.concurrency import run_in_threadpool

from hypermesh_service.data_credentials import AI_EVENTS, TURN_EVENTS, authorize_data

router = APIRouter()
PRODUCERS = {"ai-service": AI_EVENTS, "turn": TURN_EVENTS}


def persist(engine, delivery):
    envelope = delivery.envelope
    args = dict(event=delivery.event_id, tenant=envelope.tenant_id,
                payload=envelope.model_dump(mode="json"))
    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id',:id,true)"),
                   {"id": str(envelope.tenant_id)})
        inserted = db.scalar(text("""
            INSERT INTO consumer_event_inbox(consumer,event_id,tenant_id,envelope,received_at)
            VALUES ('events-http',:event,:tenant,:payload,now())
            ON CONFLICT DO NOTHING RETURNING event_id
        """).bindparams(bindparam("payload", type_=JSONB)), args)
        if inserted is None:
            previous = db.scalar(text("""
                SELECT envelope FROM consumer_event_inbox WHERE consumer='events-http'
                AND event_id=:event AND tenant_id=:tenant
            """), args)
            if previous != args["payload"]:
                raise HTTPException(409, "Event identity already used")
    return inserted is None


@router.post("/events")
async def ingest(request: Request):
    tokens = {name: token for name, role in PRODUCERS.items()
              if (token := os.environ.get(role, "").strip())}
    delivery = await authenticated_delivery(request, tokens)
    envelope = delivery.envelope
    role = PRODUCERS.get(envelope.service)
    if not role or not producer_owns_event(envelope.service, envelope.event_type):
        raise HTTPException(403, "Producer does not own this event")
    authorize_data(request, role)
    if request.headers.getlist("idempotency-key") != [str(delivery.event_id)]:
        raise HTTPException(400, "Event identity differs")
    if not envelope.tenant_id or request.headers.getlist("x-tenant-id") not in ([], [str(envelope.tenant_id)]):
        raise HTTPException(403, "Event tenant differs")
    if str(envelope.payload.get("tenant_id", envelope.tenant_id)) != str(envelope.tenant_id):
        raise HTTPException(403, "Payload tenant differs")
    try:
        validate_event_envelope(envelope)
    except ValueError:
        raise HTTPException(422, "Invalid event") from None
    engine = getattr(getattr(request.app.state, "hm_persist", None), "engine", None)
    if engine is None:
        raise HTTPException(503, "Event persistence unavailable")
    duplicate = await run_in_threadpool(persist, engine, delivery)
    return {"event_id": str(delivery.event_id), "committed": True, "duplicate": duplicate}
