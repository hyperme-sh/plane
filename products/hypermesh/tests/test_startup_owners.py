import asyncio
from contextlib import nullcontext
from secrets import token_hex
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from hypermesh_service import startup_owners as owners
from hypermesh_service.lease_auth import current_billing_principal
from hypermesh_service.startup_lease import ISSUER, LEASE, ORG, OWNER, TENANT

STAMP = "a" * 64
BODY = {"mapping_sha256": STAMP}
USER = "/hypermesh/internal/user/startup/"
ACL = f"/hypermesh/internal/acl/{TENANT}/startup-listing/{OWNER}"


@pytest.fixture
def service(monkeypatch):
    user, acl = token_hex(32), token_hex(32)
    for key, value in {
        owners.USER_STARTUP: user, owners.ACL_STARTUP: acl, "KEYCLOAK_ISSUER": ISSUER,
        "HYPERMESH_DEPLOYMENT_TIER": "test", "STARTUP_TEST_OWNER_CONFIG_FILE": "/private",
        "DATABASE_URL": "postgresql+psycopg://plane_runtime@postgres:5432/plane",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(owners.startup, "read_private", lambda path: b"{}")
    monkeypatch.setattr(owners, "validate_mapping", lambda doc, stamp: owners.require(stamp == STAMP))
    db = MagicMock()
    db.execute.return_value.mappings.return_value.one_or_none.return_value = None
    db.scalar.return_value = True
    db.execute.return_value.first.return_value = (str(OWNER),)
    db.execute.return_value.all.return_value = list(owners.ORGS.items())
    monkeypatch.setattr(owners, "transaction", lambda request, tid: nullcontext(db))
    app = FastAPI()
    app.include_router(owners.router)
    client = TestClient(app, headers={"X-Tenant-ID": str(TENANT), "Authorization": "Bearer " + user})
    return client, db, {"Authorization": "Bearer " + acl}


def test_isolation(service, monkeypatch):
    client, db, acl = service
    assert client.post(USER + "status", json=BODY, headers=acl).status_code == 403
    assert client.put(ACL, json=BODY).status_code == 403
    assert client.post(USER + "status", json=BODY, headers={"X-Tenant-ID": str(ORG)}).status_code == 403
    assert client.post(USER + "status", json=dict(mapping_sha256="b"*64)).status_code == 409
    assert client.post(USER + "bind", json=dict(BODY, subject=str(ORG))).status_code == 409
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "production")
    assert client.post(USER + "reconcile", json=BODY).status_code == 503
    db.execute.assert_not_called()


def test_reconcile_and_bind(service):
    client, db, _ = service
    result = db.execute.return_value
    result.first.return_value = (None,)
    result.scalar.side_effect = [None, 1]
    first = client.post(USER + "reconcile", json=BODY).json()
    assert first["broker_subject"] is None
    assert first == client.post(USER + "reconcile", json=BODY).json()
    assert sum("INSERT INTO users" in str(c.args[0]) for c in db.execute.call_args_list) == 1
    result.rowcount = 1
    assert client.post(USER + "bind", json=dict(BODY, subject=str(OWNER))).json()["status"] == "bound"
    result.all.return_value = []
    assert client.post(USER + "status", json=BODY).status_code == 409


def test_banned_startup_actor_gets_no_scope_or_lease(service):
    client, db, _ = service
    db.scalar.return_value = False
    scope = dict(BODY, subject=str(OWNER), tenant_id=str(TENANT), organization_id=str(ORG))
    reply = client.post(USER + "scope", json=scope)
    assert reply.status_code == 200 and reply.json() is None
    db.execute.return_value.scalar_one_or_none.assert_not_called()


def test_scope_and_listing(service):
    client, db, acl = service
    scope = dict(BODY, subject=str(OWNER), tenant_id=str(TENANT), organization_id=str(ORG))
    db.execute.return_value.scalar_one_or_none.side_effect = [None, 1]
    assert client.post(USER + "scope", json=scope).json()["startup_lease_id"] is None
    fact = client.post(USER + "scope", json=scope).json()
    assert fact["startup_lease_id"] == str(LEASE) and not fact["can_purchase"]
    db.execute.return_value.scalar.side_effect = [None, None, 1]
    assert client.get(ACL, params=BODY, headers=acl).json()["allow"] is False
    assert client.put(ACL, json=BODY, headers=acl).json()["allow"] is True
    assert client.put(ACL, json=BODY, headers=acl).json()["allow"] is True
    assert sum("INSERT INTO acl_casbin_rules" in str(c.args[0]) for c in db.execute.call_args_list) == 1
    db.execute.return_value.first.return_value = (None,)
    assert client.put(ACL, json=BODY, headers=acl).status_code == 409


def test_no_startup_checkout(monkeypatch):
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    with pytest.raises(HTTPException) as error:
        asyncio.run(current_billing_principal(None, TENANT))
    assert error.value.status_code == 403


def test_current_mapping():
    import base64
    from cryptography.hazmat.primitives.asymmetric import ec

    point = ec.generate_private_key(ec.SECP384R1()).public_key().public_numbers()
    key = ".".join(base64.urlsafe_b64encode(n.to_bytes(48, "big")).decode() for n in (point.x, point.y))
    binding = dict(version=2, sea_public_key=key,
                   platform_admin={"spanopticon": True, "hyperme.sh": False},
                   keycloak_admin={"realm": "controlplane", "enabled": False},
                   oidc=dict(issuer="https://auth.test.hyperme.sh/realms/startup-nightly",
                             broker="startup-nightly", broker_subject=str(OWNER),
                             subject="96259cb6-a67f-5d78-83ec-8f1cabc0eb44"),
                   organizations={slug: dict(tenant_id=str(TENANT), organization_id=str(org),
                                             roles=["admin", "owner"]) for slug, org in owners.ORGS.items()})
    doc = dict(schema_version=1, binding=binding, binding_sha256=owners.digest(binding),
               owner=dict(tenant_id=str(TENANT), network_id="hyperme.sh",
                          profile=dict(email="owner@startup-nightly.invalid"),
                          broker=dict(issuer=ISSUER, audience="controlplane-frontend")))
    owners.validate_mapping(doc, owners.digest(doc))
    binding["keycloak_admin"]["enabled"] = True
    doc["binding_sha256"] = owners.digest(binding)
    with pytest.raises(HTTPException):
        owners.validate_mapping(doc, owners.digest(doc))


def test_read_only_principal(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from hypermesh_service import organization_authority
    from hypermesh_service.interfaces.api import routes

    principal = SimpleNamespace(kind="tenant_session", authorization="Bearer test", sub=str(OWNER))
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    monkeypatch.setattr(routes, "require_inbound_writer", lambda request: None)
    monkeypatch.setattr(routes, "require_tenant_id", lambda request: TENANT)
    monkeypatch.setattr(routes, "require_lease_create_principal", lambda request, tenant: principal)
    monkeypatch.setattr(routes, "_refuse_banned_user", AsyncMock())
    monkeypatch.setattr(organization_authority, "identity_context", AsyncMock(return_value=SimpleNamespace(user_id=OWNER)))
    result = asyncio.run(routes.checkout_principal(None))
    assert result == dict(tenant_id=str(TENANT), renter_user_id=str(OWNER))
    principal.kind = "renter"
    with pytest.raises(HTTPException):
        asyncio.run(routes.checkout_principal(None))
