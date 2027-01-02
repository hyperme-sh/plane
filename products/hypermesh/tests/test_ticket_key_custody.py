"""Signing and gateway public-key custody unit contracts."""
import base64
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from pydantic import ValidationError
from hypermesh_ticket import TicketClaims, TicketError, issue_ticket, verify_ticket
from hypermesh_service.ticket_signing import signing_key, sign_ticket, KEY_FILE
from hypermesh_service.domain.models import GatewayPublicKey, GatewayRecord, PlaneRole, Tunnel, TunnelStatus, persist_dump
from hypermesh_service.interfaces.api.routes import register_gateway_public_key
from hypermesh_service.platform_identity import FYBER_TEST_GATEWAY_ID
from hypermesh_service.seed import MARKETPLACE_TENANT_ID
from hypermesh_service.store import new_seeded_store
from hypermesh_service.tunnels import allocate_tunnel, generate_wg_keypair


@pytest.fixture
def payment_client():
    return None


def claims():
    return TicketClaims(lease_id=uuid.uuid4(), device_id=uuid.uuid4(), gateway_id=uuid.uuid4(),
        tenant_id=uuid.uuid4(), contract_id=uuid.uuid4(), client_address="10.77.0.2/32",
        status="active", purpose="service", exp=datetime.now(UTC)+timedelta(minutes=5))


@pytest.mark.parametrize("purpose", ["renter", "ir", "service"])
def test_file_signing_verifies_with_public_key_and_preserves_all_claims(purpose):
    from dataclasses import replace

    fact = replace(claims(), purpose=purpose)
    token = sign_ticket(fact)
    encoded = token.split(".")[1]
    payload = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    assert payload["alg"] == "Ed25519" and payload["pur"] == purpose
    public=signing_key().public_key()
    verified=verify_ticket(token,gateway_id=fact.gateway_id,public_key=public)
    assert verified == TicketClaims(**{**fact.__dict__,"exp":fact.exp.replace(microsecond=0)})
    with pytest.raises(TicketError):
        issue_ticket(fact,private_key=public)
    with pytest.raises(TicketError):
        verify_ticket(token,gateway_id=fact.gateway_id,public_key=Ed25519PrivateKey.generate().public_key())


@pytest.mark.parametrize("name", ["HYPERMESH_TICKET_ED25519_PRIVATE_KEY", "HYPERMESH_DEV"])
def test_rejects_inline_or_development_signing(monkeypatch,name):
    monkeypatch.setenv(name,"forbidden-secret")
    with pytest.raises(TicketError,match="forbidden") as caught: signing_key()
    assert "forbidden-secret" not in str(caught.value)


@pytest.mark.parametrize("value", ["", "relative", "/nonexistent/key"])
def test_missing_secret_fails_closed(monkeypatch,value):
    monkeypatch.setenv(KEY_FILE,value)
    with pytest.raises(TicketError): signing_key()


async def test_gateway_registration_reuses_identity_and_refuses_rotation(app, http_client):
    store=app.state.hm_store; gateway=store.default_gateway(MARKETPLACE_TENANT_ID)
    register_gateway_public_key(store,gateway,gateway.wg_public_key)
    with pytest.raises(HTTPException) as caught:
        register_gateway_public_key(store,gateway,generate_wg_keypair()[1])
    assert caught.value.status_code==409


async def test_no_allocation_without_gateway_public_key(app, http_client):
    store=app.state.hm_store; gateway=store.default_gateway(MARKETPLACE_TENANT_ID)
    store.gateways_for(MARKETPLACE_TENANT_ID)[gateway.id]=gateway.model_copy(update={"wg_public_key":None})
    with pytest.raises(ValueError,match="not registered"):
        allocate_tunnel(store,tenant_id=MARKETPLACE_TENANT_ID,lease_id=uuid.uuid4(),device_id=uuid.uuid4())


def test_production_marketplace_selects_the_declared_gateway(monkeypatch):
    gateway_id = uuid.uuid4()
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "production")
    monkeypatch.setenv("HYPERMESH_PRIMARY_GATEWAY_ID", str(gateway_id))
    monkeypatch.setenv("HYPERMESH_PRODUCTION_WG_ENDPOINT", "wireguard.example.com:51820")
    monkeypatch.setenv("HYPERMESH_PRODUCTION_WG_OVERLAY", "10.78.0.0/24")
    store = new_seeded_store()
    tenant_id = MARKETPLACE_TENANT_ID
    registry = store.gateways_for(tenant_id)
    assert FYBER_TEST_GATEWAY_ID not in registry
    assert store.primary_gateway(tenant_id) is None

    record = GatewayRecord(
        id=gateway_id, tenant_id=tenant_id, name="production-gateway", created_at=datetime.now(UTC),
        wg_public_key=generate_wg_keypair()[1],
    )
    registry[gateway_id] = record.model_copy(update={"role": PlaneRole.HOST})
    assert store.primary_gateway(tenant_id) is None

    other_tenant = uuid.uuid4()
    tenant_gateway = record.model_copy(update={"id": uuid.uuid4(), "tenant_id": other_tenant})
    store.gateways_for(other_tenant)[tenant_gateway.id] = tenant_gateway
    assert store.primary_gateway(other_tenant) == tenant_gateway

    registry[gateway_id] = record
    tunnel = allocate_tunnel(store, tenant_id=tenant_id, lease_id=uuid.uuid4(), device_id=uuid.uuid4())
    assert (tunnel.assigned_gateway_id, tunnel.server_public_key) == (gateway_id, record.wg_public_key)
    assert tunnel.endpoint == "wireguard.example.com:51820"
    assert tunnel.client_address == "10.78.0.2/32"
    prior_device = uuid.uuid4()
    prior = tunnel.model_copy(update={"id": uuid.uuid4(), "device_id": prior_device,
                                      "assigned_gateway_id": FYBER_TEST_GATEWAY_ID})
    store.tunnels_for(tenant_id)[prior.id] = prior
    with pytest.raises(ValueError, match="different Gateway"):
        allocate_tunnel(store, tenant_id=tenant_id, lease_id=uuid.uuid4(), device_id=prior_device)
    registry[gateway_id] = record.model_copy(update={"wg_public_key": None})
    with pytest.raises(ValueError, match="not registered"):
        allocate_tunnel(store, tenant_id=tenant_id, lease_id=uuid.uuid4(), device_id=tunnel.device_id)


@pytest.mark.parametrize("tier, gateway_id", [
    ("production", str(FYBER_TEST_GATEWAY_ID)),
    ("production", "invalid"),
    ("production", str(uuid.UUID(int=0))),
    ("test", "14fa038e-903b-4315-8bf4-8f8c7cb736ea"),
])
def test_invalid_production_gateway_configuration_is_refused(monkeypatch, tier, gateway_id):
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", tier)
    monkeypatch.setenv("HYPERMESH_PRIMARY_GATEWAY_ID", gateway_id)
    if tier == "production":
        monkeypatch.setenv("HYPERMESH_PRODUCTION_WG_ENDPOINT", "wireguard.example.com:51820")
        monkeypatch.setenv("HYPERMESH_PRODUCTION_WG_OVERLAY", "10.78.0.0/24")
    with pytest.raises(ValueError, match="HYPERMESH_PRIMARY_GATEWAY_ID"):
        new_seeded_store()


def test_legacy_private_material_is_not_loaded_serialized_or_returned():
    private,public=generate_wg_keypair()
    row=Tunnel(id=uuid.uuid4(),tenant_id=uuid.uuid4(),device_id=uuid.uuid4(),lease_id=None,
        status=TunnelStatus.ALLOCATED,endpoint="gateway:51820",server_public_key=public,
        server_private_key=private,peer_private_key=private,allowed_ips="10.77.0.0/24",
        client_address="10.77.0.2/32",created_at=datetime.now(UTC))
    assert row.server_private_key is None and row.peer_private_key is None
    assert "server_private_key" not in row.to_gateway_response().model_dump()
    assert private not in json.dumps(persist_dump(row))


@pytest.mark.parametrize("value", ["not-base64",base64.b64encode(bytes(32)).decode(),base64.b64encode(b"short").decode()])
def test_public_key_registration_rejects_invalid_keys(value):
    with pytest.raises(ValidationError): GatewayPublicKey(public_key=value)


async def test_registration_requires_gateway_identity_and_rejects_private_material(http_client, tenant_headers):
    from test_lease_ticket import _gateway_headers
    headers, _ = await _gateway_headers(http_client, tenant_headers)
    assert (await http_client.post("/api/v1/hypermesh/gateway/wireguard",headers=tenant_headers,json={"public_key":generate_wg_keypair()[1]})).status_code == 401
    assert (await http_client.post("/api/v1/hypermesh/gateway/wireguard",headers=headers,json={"public_key":generate_wg_keypair()[1],"private_key":"never-store"})).status_code == 422


async def test_registration_refreshes_stale_replica_before_conflict_check(app, http_client):
    store = app.state.hm_store
    gateway = store.default_gateway(MARKETPLACE_TENANT_ID)
    original = gateway.wg_public_key
    # Simulate a replica cache from before the first durable registration.
    store.gateways[MARKETPLACE_TENANT_ID][gateway.id] = gateway.model_copy(update={"wg_public_key": None})
    with pytest.raises(HTTPException) as caught:
        register_gateway_public_key(store, gateway, generate_wg_keypair()[1])
    assert caught.value.status_code == 409
    assert store.gateways_for(MARKETPLACE_TENANT_ID)[gateway.id].wg_public_key == original


def test_allocation_refreshes_public_registration_from_another_replica():
    from hypermesh_service.store import HypermeshStore
    from hypermesh_service.domain.models import GatewayRecord
    store = HypermeshStore()
    gateway = GatewayRecord(id=uuid.uuid4(), tenant_id=MARKETPLACE_TENANT_ID,
                            name="unit-gateway", created_at=datetime.now(UTC),
                            wg_public_key=generate_wg_keypair()[1])
    store.gateways_for(MARKETPLACE_TENANT_ID)[gateway.id] = gateway
    public = gateway.wg_public_key
    store.gateways[MARKETPLACE_TENANT_ID][gateway.id] = gateway.model_copy(update={"wg_public_key": None})
    tunnel = allocate_tunnel(store, tenant_id=MARKETPLACE_TENANT_ID,
                            lease_id=uuid.uuid4(), device_id=uuid.uuid4())
    assert tunnel.server_public_key == public


async def test_credential_renewal_preserves_durable_public_key_on_stale_replica(app, http_client, tenant_headers):
    from test_lease_ticket import internal_settle_headers
    issued = await http_client.post("/api/v1/hypermesh/internal/gateways",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        params={"name": "credential-renewal-gateway"})
    assert issued.status_code == 201
    store = app.state.hm_store
    gateway = next(row for row in store.gateways_for(MARKETPLACE_TENANT_ID).values()
                   if row.name == "credential-renewal-gateway")
    public = generate_wg_keypair()[1]
    register_gateway_public_key(store, gateway, public)
    store.gateways[MARKETPLACE_TENANT_ID][gateway.id] = gateway.model_copy(update={"wg_public_key":None})
    response = await http_client.post('/api/v1/hypermesh/internal/gateways',
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),params={'name':gateway.name})
    assert response.status_code == 201
    assert store.gateways_for(MARKETPLACE_TENANT_ID)[gateway.id].wg_public_key == public
    with pytest.raises(HTTPException):
        register_gateway_public_key(store, gateway, generate_wg_keypair()[1])


async def test_rotated_gateway_secret_cannot_register_through_stale_replica(app, http_client):
    from test_lease_ticket import internal_settle_headers
    issued = await http_client.post('/api/v1/hypermesh/internal/gateways',
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID), params={'name':'rotated-keyless-gateway'})
    assert issued.status_code == 201
    store = app.state.hm_store
    gateway = next(row for row in store.gateways_for(MARKETPLACE_TENANT_ID).values()
                   if row.name == 'rotated-keyless-gateway')
    rotated = await http_client.post('/api/v1/hypermesh/internal/gateways',
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID), params={'name':gateway.name})
    assert rotated.status_code == 201
    current = store.gateways_for(MARKETPLACE_TENANT_ID)[gateway.id]
    # Model a request authenticated before rotation, then waiting for the lock.
    store.gateways[MARKETPLACE_TENANT_ID][gateway.id] = gateway
    with pytest.raises(HTTPException) as caught:
        register_gateway_public_key(store, gateway, generate_wg_keypair()[1])
    assert caught.value.status_code == 401
    assert store.gateways_for(MARKETPLACE_TENANT_ID)[gateway.id].wg_public_key is None
    public = generate_wg_keypair()[1]
    register_gateway_public_key(store, current, public)
    assert store.gateways_for(MARKETPLACE_TENANT_ID)[gateway.id].wg_public_key == public
