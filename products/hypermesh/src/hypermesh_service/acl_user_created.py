"""One ACL receipt, profile rule and policy notification per directory fact."""
from hashlib import sha256
import json
from uuid import NAMESPACE_URL, UUID, uuid5

from controlplane_events.contracts import validate_event_envelope
from controlplane_events.envelope import ControlPlaneEventEnvelope
from controlplane_events.payloads import AclPolicyUpdatedPayload
from controlplane_events.payloads.user_created import UserCreatedEvent
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import ACL_CREATED
from hypermesh_service.private_data import database, result

router = APIRouter(prefix="/hypermesh/internal/acl")
UPDATED = "acl.policy.updated.v1"


class Delivery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: UUID
    envelope: dict


def facts(body):
    try:
        envelope = ControlPlaneEventEnvelope.model_validate(body.envelope)
        tenant = envelope.tenant_id
        if (envelope.service != "user-service" or envelope.event_type != "user.created.v1"
                or not tenant or not tenant.int or envelope.schema_version != 1
                or "occurred_at" not in body.envelope
                or body.envelope.get("event_id") not in (None, str(body.event_id))):
            raise ValueError()
        try:
            validate_event_envelope(envelope)
        except Exception:
            # The events library raises implementation-specific schema errors.
            raise ValueError("Invalid user event contract") from None
        user = UserCreatedEvent.model_validate(envelope.payload)
        if (user.tenant_id != str(tenant) or not user.user_id.int or
                body.event_id != uuid5(NAMESPACE_URL, f"user-service:{tenant}:user.created.v1:{user.user_id}")):
            raise ValueError()
        encoded = json.dumps(body.envelope, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return tenant, str(user.user_id), sha256(encoded.encode()).hexdigest()
    except (ValueError, TypeError):
        raise HTTPException(400, "Invalid directory fact") from None


def apply(db, tenant, subject, event_id, digest):
    params = dict(tenant=tenant, subject=subject, event=event_id, receipt=json.dumps({"sha256": digest}))
    db.execute(text("SELECT set_config('app.current_tenant_id', :value, true)"), {"value": str(tenant)})
    if not db.scalar(text("SELECT id FROM tenants WHERE id=:tenant AND is_active FOR UPDATE"), params):
        raise HTTPException(403, "Tenant unavailable")
    inserted = db.scalar(text("""
        INSERT INTO consumer_event_inbox(consumer,event_id,tenant_id,envelope,received_at)
        VALUES ('acl-service',:event,:tenant,CAST(:receipt AS jsonb),now())
        ON CONFLICT DO NOTHING RETURNING event_id
    """), params)
    if not inserted:
        if not db.scalar(text("""
            SELECT true FROM consumer_event_inbox WHERE consumer='acl-service'
            AND event_id=:event AND tenant_id=:tenant AND envelope=CAST(:receipt AS jsonb)
        """), params):
            raise HTTPException(409, "Directory event conflict")
        return False
    db.execute(text("""
        INSERT INTO acl_casbin_rules(tenant_id,ptype,v0,v1,v2)
        SELECT CAST(:tenant AS uuid),'p',CAST(:subject AS varchar),'user_profile','read'
        WHERE NOT EXISTS (SELECT 1 FROM acl_casbin_rules WHERE tenant_id=:tenant
            AND ptype='p' AND v0=CAST(:subject AS varchar) AND v1='user_profile' AND v2='read'
            AND v3 IS NULL AND v4 IS NULL AND v5 IS NULL)
    """), params)
    payload = AclPolicyUpdatedPayload(
        tenant_id=tenant, operation="added", ptype="p", actor_sub="system:user-created-consumer",
        rule_preview=f"p,{subject},user_profile,read",
    )
    notification = ControlPlaneEventEnvelope(service="acl-service", tenant_id=tenant,
        event_type=UPDATED, payload=payload.to_envelope_payload())
    validate_event_envelope(notification)
    db.execute(text("""
        INSERT INTO service_outbox(id,tenant_id,envelope) VALUES (:id,:tenant,CAST(:body AS jsonb))
    """), dict(id=uuid5(NAMESPACE_URL, f"acl-service:{tenant}:{UPDATED}:{event_id}"),
               tenant=tenant, body=notification.model_dump_json()))
    return True


@router.post("/user-created")
def user_created(body: Delivery, request: Request):
    engine = database(request, ACL_CREATED)
    tenant, subject, digest = facts(body)
    if (request.headers.getlist("x-tenant-id") != [str(tenant)]
            or request.headers.getlist("idempotency-key") != [str(body.event_id)]):
        raise HTTPException(403, "Directory binding mismatch")
    try:
        with engine.begin() as db:
            created = apply(db, tenant, subject, body.event_id, digest)
    except SQLAlchemyError:
        raise HTTPException(503, "Directory operation unavailable") from None
    return result(event_id=str(body.event_id), committed=True, duplicate=not created)
