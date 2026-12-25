"""Atomic Auth issuance and event publication, without bearer token storage."""
import os
import secrets
from typing import Literal
from uuid import UUID, NAMESPACE_URL, uuid5

from hypermesh_service.credential_guard import guard_credential
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB

from controlplane_events.contracts import validate_event_envelope
from controlplane_events.delivery import MAX_DELIVERY_BYTES, delivery_body
from controlplane_events.envelope import ControlPlaneEventEnvelope
from controlplane_events.publisher import refuse_forbidden_payload

router = APIRouter()


class AuthEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_type: Literal["auth.login.success.v1", "auth.token.issued.v1"]
    payload: dict


class Issuance(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID | None
    token_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    events: list[AuthEvent] = Field(max_length=2)


def authorize(request: Request):
    secret = os.getenv("PLANE_AUTH_ISSUANCE_TOKEN", "").strip()
    guard_credential(secret, "PLANE_AUTH_ISSUANCE_TOKEN")
    if not secret:
        raise HTTPException(503, "Auth persistence unavailable")
    headers = request.headers.getlist("authorization")
    if len(headers) != 1 or not secrets.compare_digest(
        headers[0].encode(), f"Bearer {secret}".encode()
    ):
        raise HTTPException(403, "Auth credential required")


def prepare(body):
    tenant = body.tenant_id or UUID(int=0)
    kinds = {event.event_type for event in body.events}
    if (body.tenant_id == UUID(int=0) or len(kinds) != len(body.events)
            or bool(kinds) != bool(body.tenant_id)):
        raise HTTPException(422, "Invalid Auth event scope")
    operation = uuid5(NAMESPACE_URL, f"auth-service:{tenant}:{body.token_sha256}")
    events = {}
    for event in body.events:
        identifier = uuid5(operation, event.event_type)
        try:
            refuse_forbidden_payload(event.payload)
            envelope = ControlPlaneEventEnvelope(
                service="auth-service", tenant_id=tenant,
                event_type=event.event_type, payload=event.payload,
            )
            validate_event_envelope(envelope)
            if len(delivery_body(identifier, envelope)) > MAX_DELIVERY_BYTES:
                raise ValueError()
        except Exception:  # Event validators use several exception types. Never echo payloads.
            raise HTTPException(422, "Invalid Auth event") from None
        events[identifier] = envelope.model_dump(mode="json")
    return tenant, operation, events


_INSERT_EVENT = text("""
    INSERT INTO service_outbox(id,tenant_id,envelope)
    VALUES (:id,:tenant,:envelope) ON CONFLICT (id) DO NOTHING RETURNING id
""").bindparams(bindparam("envelope", type_=JSONB))


def store(db, tenant, operation, digest, events):
    db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"),
               {"tenant": str(tenant)})
    values = {"id": operation, "tenant": tenant, "digest": digest}
    issued = db.scalar(text("""
        INSERT INTO auth_token_issuance(id,tenant_id,token_sha256)
        VALUES (:id,:tenant,:digest) ON CONFLICT DO NOTHING RETURNING id
    """), values)
    if issued is None and db.scalar(text("""
        SELECT id FROM auth_token_issuance
        WHERE id=:id AND tenant_id=:tenant AND token_sha256=:digest
    """), values) != operation:
        raise HTTPException(409, "Issuance conflict")
    for identifier in sorted(events):
        encoded = events[identifier]
        params = {"id": identifier, "tenant": tenant, "envelope": encoded}
        if db.scalar(_INSERT_EVENT, params) is None:
            prior = db.scalar(text("""
                SELECT envelope FROM service_outbox WHERE id=:id AND tenant_id=:tenant
            """), params)
            fields = ("service", "tenant_id", "event_type", "schema_version", "payload")
            if not prior or any(prior.get(k) != encoded.get(k) for k in fields):
                raise HTTPException(409, "Auth event conflict")


@router.post("/hypermesh/internal/auth/issuances", dependencies=[Depends(authorize)])
def issue(body: Issuance, request: Request):
    engine = getattr(getattr(request.app.state, "hm_persist", None), "engine", None)
    if engine is None:
        raise HTTPException(503, "Auth persistence unavailable")
    tenant, operation, events = prepare(body)
    with engine.begin() as db:
        store(db, tenant, operation, body.token_sha256, events)
    return {"issuance_id": operation, "event_ids": list(events)}


@router.get("/hypermesh/internal/auth/issuances/ready", dependencies=[Depends(authorize)])
def readiness(request: Request):
    """Check the actual runtime connection and privileges without minting a token."""
    from sqlalchemy.exc import SQLAlchemyError
    from fastapi import Response

    engine = getattr(getattr(request.app.state, "hm_persist", None), "engine", None)
    if engine is None:
        raise HTTPException(503, "Auth persistence unavailable")
    try:
        with engine.connect() as db:
            available = db.scalar(text("""
                SELECT NOT pg_is_in_recovery()
                    AND current_setting('transaction_read_only') = 'off'
                    AND has_table_privilege('auth_token_issuance', 'SELECT')
                    AND has_table_privilege('auth_token_issuance', 'INSERT')
                    AND has_table_privilege('service_outbox', 'SELECT')
                    AND has_table_privilege('service_outbox', 'INSERT')
            """))
    except SQLAlchemyError:
        raise HTTPException(503, "Auth persistence unavailable") from None
    if available is not True:
        raise HTTPException(503, "Auth persistence unavailable")
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
