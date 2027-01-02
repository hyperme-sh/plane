"""Production Plane refuses TEST gateway fallbacks at startup."""
import uuid
from datetime import UTC, datetime

import pytest

from hypermesh_service.domain.models import GatewayRecord, PlaneRole
from hypermesh_service.domain.models import DEFAULT_WG_ENDPOINT, WG_OVERLAY_NET
from hypermesh_service.platform_identity import FYBER_TEST_GATEWAY_ID, MARKETPLACE_TENANT_ID
from hypermesh_service.store import new_seeded_store
from hypermesh_service.tunnels import allocate_tunnel, generate_wg_keypair

_PRODUCTION_ENV = {
    "HYPERMESH_DEPLOYMENT_TIER": "production",
    "HYPERMESH_PRODUCTION_WG_ENDPOINT": "wireguard.example.com:51820",
    "HYPERMESH_PRODUCTION_WG_OVERLAY": "10.78.0.0/24",
}


def _apply(monkeypatch, values: dict[str, str]) -> None:
    for key, value in values.items():
        monkeypatch.setenv(key, value)


@pytest.fixture
def production_env(monkeypatch):
    gateway_id = str(uuid.uuid4())
    _apply(monkeypatch, _PRODUCTION_ENV | {"HYPERMESH_PRIMARY_GATEWAY_ID": gateway_id})
    return gateway_id


@pytest.mark.parametrize(
    "missing",
    (
        "HYPERMESH_PRIMARY_GATEWAY_ID",
        "HYPERMESH_PRODUCTION_WG_ENDPOINT",
        "HYPERMESH_PRODUCTION_WG_OVERLAY",
    ),
)
def test_production_startup_names_each_missing_setting(monkeypatch, production_env, missing):
    _apply(monkeypatch, _PRODUCTION_ENV | {"HYPERMESH_PRIMARY_GATEWAY_ID": production_env})
    monkeypatch.delenv(missing, raising=False)
    with pytest.raises(ValueError, match=missing):
        new_seeded_store()


def test_test_tier_still_seeds_test_gateway(monkeypatch):
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    monkeypatch.delenv("HYPERMESH_PRIMARY_GATEWAY_ID", raising=False)
    store = new_seeded_store()
    assert FYBER_TEST_GATEWAY_ID in store.gateways_for(MARKETPLACE_TENANT_ID)


def test_production_does_not_seed_test_gateway(monkeypatch, production_env):
    store = new_seeded_store()
    assert FYBER_TEST_GATEWAY_ID not in store.gateways_for(MARKETPLACE_TENANT_ID)


def test_non_marketplace_production_tunnel_uses_production_wireguard(monkeypatch, production_env):
    store = new_seeded_store()
    tenant_id = uuid.uuid4()
    _, public = generate_wg_keypair()
    gateway = GatewayRecord(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        name="tenant-gateway",
        role=PlaneRole.GATEWAY,
        wg_public_key=public,
        created_at=datetime.now(UTC),
    )
    store.gateways_for(tenant_id)[gateway.id] = gateway
    tunnel = allocate_tunnel(
        store, tenant_id=tenant_id, lease_id=uuid.uuid4(), device_id=uuid.uuid4(),
    )
    assert tunnel.endpoint == "wireguard.example.com:51820"
    assert tunnel.endpoint != DEFAULT_WG_ENDPOINT
    assert WG_OVERLAY_NET not in tunnel.allowed_ips
    assert tunnel.client_address.startswith("10.78.")