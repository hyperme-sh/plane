"""HTTP delivery of committed device, job, and lease-boundary facts."""

import asyncio
import logging
import os
from pathlib import Path
from sqlalchemy import bindparam, text
from controlplane_api.event_types import GROUP_MEMBER_ADDED_V1, GROUP_MEMBER_REMOVED_V1
from controlplane_events.contracts import validate_event_envelope
from controlplane_events.envelope import ControlPlaneEventEnvelope
from controlplane_events.http_relay import HttpEventSender
from hypermesh_service import events
from hypermesh_service.lease_outcome_relay import run_lease_outcome_relay

logger = logging.getLogger(__name__)
EVENT_TYPES = (
    "plane.peer.handshaken.v1",
    'plane.lease.usage.recorded.v1',
    events.DEVICE_ENROLLED_V1,
    events.DEVICE_DEENROLLED_V1,
    events.CERT_PATH_B_PASSED_V1,
    events.CERT_PATH_B_FAILED_V1,
    events.INSTANCE_CHECK_FAILED_V1,
    events.LEASE_STARTED_V1,
    events.LEASE_ENDED_V1,
    events.LEASE_FAILED_V1,
)


AUTH_TYPES = ("auth.login.success.v1", "auth.token.issued.v1")


def relay_auth_batch(engine, tenant_id, sender, *, limit=100):
    return _relay(engine, tenant_id, sender, AUTH_TYPES, limit)


def relay_owner_batch(engine, tenant_id, sender, *, limit=100):
    return _relay(engine, tenant_id, sender, EVENT_TYPES, limit)


def _relay(engine, tenant_id, sender, event_types, limit, *, producer=None):
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("Invalid owner event batch limit")
    with engine.begin() as db:
        db.execute(
            text("SELECT set_config('app.current_tenant_id',:tenant,true)"),
            {"tenant": str(tenant_id)},
        )
        rows = db.execute(
            text(
                """SELECT id,envelope FROM service_outbox
            WHERE tenant_id=:tenant AND delivered_at IS NULL
              AND envelope->>'event_type' IN :event_types
            ORDER BY created_at,id LIMIT :limit FOR UPDATE SKIP LOCKED"""
            ).bindparams(bindparam("event_types", expanding=True)),
            {"tenant": tenant_id, "event_types": event_types, "limit": limit},
        ).all()
        for identifier, payload in rows:
            envelope = ControlPlaneEventEnvelope.model_validate(payload)
            validate_event_envelope(envelope)
            if (
                envelope.tenant_id != tenant_id
                or envelope.event_type not in event_types
                or (producer is not None and envelope.service != producer)
            ):
                raise ValueError("Owner event scope differs")
            sender(identifier, envelope)
            db.execute(
                text("UPDATE service_outbox SET delivered_at=now() WHERE id=:id"),
                {"id": identifier},
            )
        return len(rows)


def start_owner_event_relay(database_url, stop, *, blocked=lambda: False, engine=None):
    url = os.environ.get("HYPERMESH_EVENTS_INGEST_URL", "").strip()
    path = os.environ.get("HYPERMESH_EVENTS_PRODUCER_TOKEN_FILE", "").strip()
    token = (
        Path(path).read_text().strip()
        if path
        else os.environ.get("HYPERMESH_EVENTS_PRODUCER_TOKEN", "").strip()
    )
    if not database_url or not url or not token:
        logger.warning(
            "Owner event HTTP delivery requires HYPERMESH_EVENTS_INGEST_URL and a producer token; queued rows remain pending"
        )
        return None
    sender = HttpEventSender(url, token)
    return asyncio.create_task(
        run_lease_outcome_relay(
            database_url, sender, stop, blocked=blocked, batch=relay_owner_batch, engine=engine
        )
    )

def start_auth_relay(database_url, stop, *, blocked, engine):
    url = os.getenv("HYPERMESH_EVENTS_INGEST_URL", "").strip()
    token = os.getenv("AUTH_EVENTS_PRODUCER_TOKEN", "").strip()
    if not database_url or not url or not token:
        return None
    return asyncio.create_task(run_lease_outcome_relay(
        database_url, HttpEventSender(url, token), stop,
        blocked=blocked, batch=relay_auth_batch, engine=engine,
    ))


def relay_budget_batch(engine, tenant_id, sender, *, limit=100):
    return _relay(engine, tenant_id, sender, ("budget.allocated.v1",), limit)


def start_budget_relay(database_url, stop, *, blocked, engine):
    url = os.getenv("HYPERMESH_EVENTS_INGEST_URL", "").strip()
    token = os.getenv("PAYMENT_EVENTS_PRODUCER_TOKEN", "").strip()
    if not database_url or not url or not token:
        return None
    return asyncio.create_task(run_lease_outcome_relay(
        database_url, HttpEventSender(url, token), stop,
        blocked=blocked, batch=relay_budget_batch, engine=engine,
    ))


def relay_listing_batch(engine, tenant_id, sender, *, limit=100):
    return _relay(engine, tenant_id, sender, ("listing.created.v1",), limit)


def start_listing_relay(database_url, stop, *, blocked, engine):
    url = os.getenv("HYPERMESH_EVENTS_INGEST_URL", "").strip()
    token = os.getenv("MARKETPLACE_EVENTS_PRODUCER_TOKEN", "").strip()
    if not database_url or not url or not token:
        return None
    return asyncio.create_task(run_lease_outcome_relay(
        database_url, HttpEventSender(url, token), stop,
        blocked=blocked, batch=relay_listing_batch, engine=engine,
    ))


def relay_membership_batch(engine, tenant_id, sender, *, limit=100):
    return _relay(engine, tenant_id, sender, (GROUP_MEMBER_ADDED_V1, GROUP_MEMBER_REMOVED_V1),
                  limit, producer="user-service")


def start_membership_relay(database_url, stop, *, blocked, engine):
    url = os.getenv("HYPERMESH_EVENTS_INGEST_URL", "").strip()
    token = os.getenv("USER_EVENTS_PRODUCER_TOKEN", "").strip()
    if not database_url or not url or not token:
        return None
    return asyncio.create_task(run_lease_outcome_relay(
        database_url, HttpEventSender(url, token), stop,
        blocked=blocked, batch=relay_membership_batch, engine=engine,
    ))


def relay_ai_batch(engine, tenant_id, sender, *, limit=100):
    return _relay(engine, tenant_id, sender, ("tokens.used.v1",), limit, producer="ai-service")


def start_ai_relay(database_url, stop, *, blocked, engine):
    url = os.getenv("AI_EVENTS_INGEST_URL", os.getenv("HYPERMESH_EVENTS_INGEST_URL", "")).strip()
    token = os.getenv("AI_EVENTS_PRODUCER_TOKEN", "").strip()
    if not token and url == "http://127.0.0.1:8000/events":
        token = os.getenv("PLANE_AI_EVENTS_TOKEN", "").strip()
    if not database_url or not url or not token:
        return None
    return asyncio.create_task(run_lease_outcome_relay(
        database_url, HttpEventSender(url, token), stop,
        blocked=blocked, batch=relay_ai_batch, engine=engine,
    ))
