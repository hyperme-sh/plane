"""Private Events handoff for authenticated room deliveries."""
from contextlib import contextmanager
import json
import os
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import ROOM_EVENTS
from hypermesh_service.private_data import database, result

router = APIRouter(prefix="/hypermesh/internal/room-webhooks")
Principal = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{64}[.][A-Za-z0-9_-]{64}$")]
Identifier = Annotated[str, Field(pattern=r"^[!-~]{1,256}$")]


class Scope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant: UUID


class Owner(Scope):
    room: Identifier
    owner: Principal


class Subscribe(Owner):
    recipient: Principal


class Remove(Owner):
    subscription: UUID


class Recipient(Scope):
    room: Identifier
    subscription: UUID
    recipient: Principal


class Inbox(Recipient):
    after: int = Field(default=0, strict=True, ge=0, le=2**63 - 1)


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    type: Literal["room.message.created"]
    author: Principal
    message: Identifier
    text: str = Field(min_length=1, max_length=4096, pattern=r"^[^\x00]+$")
    createdAt: int = Field(ge=0, le=2**53 - 1)


class ObjectChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    type: Literal["room.object.created", "room.object.updated"]
    author: Principal
    object: Identifier
    kind: Literal["task", "issue"]
    changedAt: int = Field(ge=0, le=2**53 - 1)


class Delivery(Recipient):
    eventId: Identifier
    event: Message | ObjectChange = Field(discriminator="type")


@contextmanager
def transaction(request, body):
    engine = database(request, ROOM_EVENTS)
    if not body.tenant.int or str(body.tenant) != os.getenv("PLANE_ROOM_EVENTS_TENANT_ID"):
        raise HTTPException(403, "Wrong Events tenant")
    try:
        with engine.begin() as db:
            db.execute(text("SET LOCAL lock_timeout = '1s'"))
            db.execute(text("SELECT set_config('app.current_tenant_id', :id, true)"), {"id": str(body.tenant)})
            params = body.model_dump(exclude={"event"})
            # Serialize quota checks, revocation and delivery for this tenant.
            if not db.scalar(text("SELECT id FROM tenants WHERE id=:tenant AND is_active FOR UPDATE"), params):
                raise HTTPException(403, "Inactive tenant")
            db.execute(text("""
                DELETE FROM room_inbox WHERE tenant_id=:tenant
                AND received_at <= clock_timestamp() - interval '24 hours'
            """), params)
            yield db, params
    except SQLAlchemyError:
        raise HTTPException(503, "Room persistence unavailable") from None


@router.post("/subscribe")
def subscribe(request: Request, body: Subscribe):
    with transaction(request, body) as (db, params):
        rows = db.execute(text("""
            SELECT id, room, owner, recipient FROM room_subscriptions WHERE tenant_id=:tenant
        """), params).all()
        owned = [row for row in rows if row.owner == body.owner]
        for row in owned:
            if row.room == body.room and row.recipient == body.recipient:
                return result(subscription=str(row.id))
        if len(rows) >= 128 or len(owned) >= 8:
            raise HTTPException(429, "Subscription limit")
        identifier = uuid4()
        db.execute(text("""
            INSERT INTO room_subscriptions (tenant_id,id,room,owner,recipient)
            VALUES (:tenant,:id,:room,:owner,:recipient)
        """), params | {"id": identifier})
        return result(subscription=str(identifier))


@router.post("/list")
def subscriptions(request: Request, body: Owner):
    with transaction(request, body) as (db, params):
        rows = db.execute(text("""
            SELECT id, recipient FROM room_subscriptions
            WHERE tenant_id=:tenant AND owner=:owner AND room=:room ORDER BY id
        """), params)
        return result(subscriptions=[dict(subscription=str(row.id), recipient=row.recipient) for row in rows])


@router.post("/remove")
def remove(request: Request, body: Remove):
    with transaction(request, body) as (db, params):
        db.execute(text("""
            DELETE FROM room_subscriptions
            WHERE tenant_id=:tenant AND owner=:owner AND room=:room AND id=:subscription
        """), params)
        return result(ok=True)


def require_recipient(db, params):
    if not db.scalar(text("""
        SELECT id FROM room_subscriptions
        WHERE tenant_id=:tenant AND id=:subscription AND recipient=:recipient AND room=:room
    """), params):
        raise HTTPException(404, "Unknown subscription")


@router.post("/receive")
def receive(request: Request, body: Delivery):
    with transaction(request, body) as (db, params):
        require_recipient(db, params)
        event = body.event.model_dump()
        previous = db.scalar(text("""
            SELECT event FROM room_inbox
            WHERE tenant_id=:tenant AND subscription=:subscription AND event_id=:eventId
        """), params)
        if previous is not None:
            if previous != event:
                raise HTTPException(409, "Event identifier reused")
            return result(accepted=True)
        if db.scalar(text("SELECT count(*) FROM room_inbox WHERE tenant_id=:tenant"), params) >= 4096:
            raise HTTPException(429, "Room inbox full")
        db.execute(text("""
            INSERT INTO room_inbox (tenant_id,subscription,event_id,event)
            VALUES (:tenant,:subscription,:eventId,CAST(:payload AS jsonb))
        """), params | {"payload": json.dumps(event)})
        return result(accepted=True)


@router.post("/inbox")
def inbox(request: Request, body: Inbox):
    with transaction(request, body) as (db, params):
        require_recipient(db, params)
        rows = db.execute(text("""
            SELECT event_id, event, position FROM room_inbox
            WHERE tenant_id=:tenant AND subscription=:subscription AND position>:after
            ORDER BY position LIMIT 32
        """), params)
        return result(events=[dict(eventId=row.event_id, event=row.event, position=row.position) for row in rows])
