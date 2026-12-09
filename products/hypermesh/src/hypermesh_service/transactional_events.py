"""Derivative events are written inside the owning projection transaction."""

import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from sqlalchemy import text
from controlplane_events.envelope import ControlPlaneEventEnvelope
from controlplane_events.contracts import validate_event_envelope
from controlplane_events.outbox import enqueue
from hypermesh_service import events


_transition = ContextVar("owner_event_transition", default=None)


@contextmanager
def transition(table, key, *, reason=None):
    token = _transition.set((table, str(key), reason))
    try:
        yield
    finally:
        _transition.reset(token)


def write_transition(store, table, value, *, reason=None):
    with transition(table, value.id, reason=reason):
        getattr(store, table + "_for")(value.tenant_id)[value.id] = value


def projected_event(table, payload):
    operation = _transition.get()
    if operation is None or operation[:2] != (table, str(payload.get("id"))):
        return None
    from hypermesh_service.persist import (
        _device_from_row,
        _lease_from_row,
        _job_from_row,
    )

    kind = None
    generation = ""
    if table == "devices":
        # New registration already writes its enrollment event in host_registration.
        # This covers token enrollment and retirement through the legacy projection.
        if (
            payload.get("enrolled")
            and payload.get("enroll_token_used_hash")
            and payload.get("device_secret_hash")
        ):
            kind = events.DEVICE_ENROLLED_V1
            generation = payload["device_secret_hash"]
            value = _device_from_row(payload)
            body = value.to_enrolled_payload()
        elif not payload.get("enrolled", True) and payload.get("archived_at"):
            kind = events.DEVICE_DEENROLLED_V1
            generation = str(payload["archived_at"])
            value = _device_from_row(payload)
            body = value.to_deenrolled_payload()
    elif table == "leases":
        status = payload.get("status")
        if status == "active" and payload.get("activated_at"):
            kind = events.LEASE_STARTED_V1
        elif status == "ended" and payload.get("ended_at"):
            kind = events.LEASE_ENDED_V1
        elif status in ("failed", "refunded") and payload.get("ended_at"):
            kind = events.LEASE_FAILED_V1
        if kind:
            value = _lease_from_row(payload)
            body = value.to_event_payload()
    elif table == "jobs":
        status = payload.get("status")
        job_kind = payload.get("kind")
        if status in ("passed", "failed") and job_kind in ("path_b", "compact_cert"):
            if payload.get("dispatch_skip_reason") in (
                "Software changed before certification completed",
                "Certification result outside assigned environment",
                "Certification result missing required image hash",
            ):
                return None
            kind = (
                events.CERT_PATH_B_PASSED_V1
                if status == "passed"
                else events.CERT_PATH_B_FAILED_V1
            )
        elif status == "failed" and job_kind == "instance_check":
            kind = events.INSTANCE_CHECK_FAILED_V1
        if kind:
            value = _job_from_row(payload)
            body = value.to_event_payload()
    if kind is None:
        return None
    if operation[2] is not None:
        body["reason"] = operation[2]
    identifier = uuid.uuid5(
        uuid.NAMESPACE_URL, f"plane:{value.tenant_id}:{value.id}:{kind}:{generation}"
    )
    envelope = ControlPlaneEventEnvelope(
        service="hypermesh",
        tenant_id=value.tenant_id,
        event_type=kind,
        correlation_id=str(value.id),
        payload=body,
    )
    validate_event_envelope(envelope)
    return identifier, envelope


def enqueue_projection_event(session, table, payload):
    event = projected_event(table, payload)
    if event is None:
        return
    identifier, envelope = event
    session.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": int.from_bytes(identifier.bytes[:8], "big", signed=True)},
    )
    # A later projection update cannot rewrite the original transition fact.
    if (
        session.execute(
            text("SELECT id FROM service_outbox WHERE id=:id"), {"id": identifier}
        ).scalar()
        is not None
    ):
        return
    enqueue(session, envelope, event_id=identifier)


def enqueue_current_lease(session, tenant_id, lease_id):
    payload = session.execute(
        text(
            "SELECT row_to_json(l) FROM hypermesh_leases l WHERE tenant_id=:tenant AND id=:id"
        ),
        {"tenant": tenant_id, "id": lease_id},
    ).scalar()
    if payload is not None:
        enqueue_projection_event(session, "leases", payload)
