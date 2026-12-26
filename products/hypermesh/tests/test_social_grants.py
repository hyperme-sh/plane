"""Offline checks of the connector-only consent boundary."""
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from pydantic import ValidationError

from hypermesh_service import social_grants as social


def test_grant_never_accepts_provider_secrets_or_custom_destinations():
    grant = dict(tenant=uuid4(), grant=uuid4(), account=uuid4(), destination="atproto",
                 principal="a"*64 + "." + "b"*64, expires=2_000_000_000)
    social.Consent(**grant)
    for change in ({"destination": "custom"}, {"secret": "unexpected"}, {"expires": False},
                   {"principal": "member"}, {"account": "provider credential"}):
        with pytest.raises(ValidationError):
            social.Consent(**(grant | change))


def test_disabled_wrong_caller_and_foreign_tenant(monkeypatch):
    app = FastAPI()
    app.include_router(social.router)
    app.state.hm_persist = SimpleNamespace(engine=object())
    monkeypatch.delenv(social.SOCIAL, raising=False)
    monkeypatch.setenv("PLANE_SOCIAL_TENANT_ID", str(uuid4()))
    grant = dict(tenant=str(uuid4()), grant=str(uuid4()), account=str(uuid4()),
                 destination="nostr", principal="a"*64 + "." + "b"*64)
    with TestClient(app) as client:
        path = "/hypermesh/internal/social-grants/check"
        assert client.post(path, json=grant).status_code == 503
        monkeypatch.setenv(social.SOCIAL, "connector-only")
        assert client.post(path, json=grant).status_code == 403
        client.headers["Authorization"] = "Bearer connector-only"
        assert client.post(path, json=grant).status_code == 403
