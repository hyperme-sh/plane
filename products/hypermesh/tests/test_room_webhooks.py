"""Offline validation for the Events-to-Plane handoff."""
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from pydantic import ValidationError

from hypermesh_service import room_webhooks as rooms


def test_delivery_schema_is_bounded_and_closed():
    key = "a" * 64 + "." + "b" * 64
    scope = dict(tenant=uuid4(), room="one", subscription=uuid4(), recipient=key, eventId="evt")
    message = dict(type="room.message.created", message="msg", author=key, createdAt=1, text="sample")
    rooms.Delivery(**scope, event=message)
    rooms.Delivery(**scope, event=dict(type="room.object.updated", object="task", kind="task",
                                      author=key, changedAt=2))
    for change in ({"type": "unexpected"}, {"text": "x" * 4097}, {"text": "a" + chr(0) + "b"},
                   {"createdAt": True}, {"secret": "unexpected"}):
        with pytest.raises(ValidationError):
            rooms.Delivery(**scope, event=message | change)


def test_room_api_refuses_other_credentials_and_tenants(monkeypatch):
    app = FastAPI()
    app.include_router(rooms.router)
    app.state.hm_persist = SimpleNamespace(engine=object())
    tenant = str(uuid4())
    monkeypatch.setenv("PLANE_ROOM_EVENTS_TENANT_ID", tenant)
    monkeypatch.delenv(rooms.ROOM_EVENTS, raising=False)
    body = dict(room="room", tenant=tenant, owner="a" * 64 + "." + "b" * 64)
    with TestClient(app) as client:
        url = "/hypermesh/internal/room-webhooks/list"
        assert client.post(url, json=body).status_code == 503
        monkeypatch.setenv(rooms.ROOM_EVENTS, "events-only")
        assert client.post(url, json=body, headers={"Authorization": "Bearer other"}).status_code == 403
        client.headers["Authorization"] = "Bearer events-only"
        assert client.post(url, json=body | {"tenant": str(uuid4())}).status_code == 403
        monkeypatch.setenv("PLANE_USER_STATUS_TOKEN", "events-only")
        assert client.post(url, json=body).status_code == 503
