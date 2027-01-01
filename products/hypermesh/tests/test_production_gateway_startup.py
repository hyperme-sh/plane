"""Production Plane refuses TEST gateway fallbacks at startup."""
import uuid

import pytest

from hypermesh_service.platform_identity import FYBER_TEST_GATEWAY_ID, MARKETPLACE_TENANT_ID
from hypermesh_service.store import new_seeded_store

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