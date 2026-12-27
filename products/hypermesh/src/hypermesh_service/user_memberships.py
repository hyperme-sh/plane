"""User authorizes directory administrators. Plane commits membership and its event."""
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from controlplane_api.event_types import GROUP_MEMBER_ADDED_V1, GROUP_MEMBER_REMOVED_V1
from controlplane_events.contracts import validate_event_envelope
from controlplane_events.envelope import ControlPlaneEventEnvelope
from controlplane_events.payloads import GroupMemberAddedPayload, GroupMemberRemovedPayload
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import USER_MEMBERSHIP_WRITE
from hypermesh_service.private_data import database, result

router = APIRouter(prefix="/hypermesh/internal/user", include_in_schema=False)


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID
    group_id: UUID
    user_id: UUID
    actor_id: UUID | None
    operation: Literal["add", "remove"]


def publish(db, body, membership_id):
    fields = body.model_dump(include={"tenant_id", "group_id", "user_id"})
    if body.operation == "add":
        kind = GROUP_MEMBER_ADDED_V1
        payload = GroupMemberAddedPayload(**fields, added_by_user_id=body.actor_id)
    else:
        kind = GROUP_MEMBER_REMOVED_V1
        payload = GroupMemberRemovedPayload(**fields, removed_by_user_id=body.actor_id)
    envelope = ControlPlaneEventEnvelope(service="user-service", tenant_id=body.tenant_id,
                                         event_type=kind, payload=payload.to_envelope_payload())
    validate_event_envelope(envelope)
    event_id = uuid5(NAMESPACE_URL, f"user-service:{body.tenant_id}:{kind}:{membership_id}")
    db.execute(text("INSERT INTO service_tenants(tenant_id) VALUES (:tenant) ON CONFLICT DO NOTHING"),
               {"tenant": body.tenant_id})
    db.execute(text("""
        INSERT INTO service_outbox(id, tenant_id, envelope)
        VALUES (:id, :tenant, CAST(:envelope AS jsonb))
    """), dict(id=event_id, tenant=body.tenant_id, envelope=envelope.model_dump_json()))


def mutate(db, body):
    params = body.model_dump()
    db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"),
               {"tenant": str(body.tenant_id)})
    if not db.scalar(text("""
        SELECT id FROM tenants WHERE id=:tenant_id AND is_active FOR SHARE
    """), params):
        raise HTTPException(403, "Inactive tenant")
    if body.operation == "remove":
        # DELETE RETURNING binds the event to the row actually removed.
        row = db.scalar(text("""
            DELETE FROM user_group_memberships m USING users u, groups g
            WHERE m.tenant_id=:tenant_id AND m.user_id=:user_id AND m.group_id=:group_id
              AND u.id=m.user_id AND u.tenant_id=m.tenant_id
              AND g.id=m.group_id AND g.tenant_id=m.tenant_id
            RETURNING m.id
        """), params)
        if row is None:
            raise HTTPException(404, "Membership not found")
        return row
    if not db.scalar(text("""
        SELECT id FROM users WHERE tenant_id=:tenant_id AND id=:user_id
          AND is_active AND deleted_at IS NULL FOR SHARE
    """), params):
        raise HTTPException(404, "User not found")
    if not db.scalar(text("""
        SELECT id FROM groups WHERE tenant_id=:tenant_id AND id=:group_id FOR SHARE
    """), params):
        raise HTTPException(404, "Group not found")
    row = db.scalar(text("""
        INSERT INTO user_group_memberships(id, tenant_id, user_id, group_id)
        VALUES (:id, :tenant_id, :user_id, :group_id)
        ON CONFLICT (user_id, group_id) DO NOTHING RETURNING id
    """), dict(params, id=uuid4()))
    if row is None:
        raise HTTPException(409, "User already in group")
    return row


@router.post("/group-membership/change")
def change(body: Change, request: Request):
    engine = database(request, USER_MEMBERSHIP_WRITE)
    if not body.tenant_id.int or request.headers.getlist("x-tenant-id") != [str(body.tenant_id)]:
        raise HTTPException(403, "Membership tenant mismatch")
    try:
        with engine.begin() as db:
            membership_id = mutate(db, body)
            publish(db, body, membership_id)
    except SQLAlchemyError:
        raise HTTPException(503, "Membership change unavailable") from None
    return result(id=str(membership_id))
