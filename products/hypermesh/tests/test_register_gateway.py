import uuid

import pytest

from hypermesh_service.domain.models import new_gateway_secret
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID
from hypermesh_service.register_gateway import register
from hypermesh_service.store import HypermeshStore, new_seeded_store

_PRODUCTION_WG = {
    "HYPERMESH_PRODUCTION_WG_ENDPOINT": "wireguard.example.com:51820",
    "HYPERMESH_PRODUCTION_WG_OVERLAY": "10.78.0.0/24",
}


@pytest.fixture
def production(monkeypatch):
    gateway_id = uuid.uuid4()
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "production")
    monkeypatch.setenv("MARKETPLACE_TENANT_ID", str(MARKETPLACE_TENANT_ID))
    monkeypatch.setenv("HYPERMESH_PRIMARY_GATEWAY_ID", str(gateway_id))
    for key, value in _PRODUCTION_WG.items():
        monkeypatch.setenv(key, value)
    return MemoryPersistSession(), gateway_id


def test_existing_replica_sees_registration_without_rotation(production):
    persist, declared_id = production
    replica = HypermeshStore(persist)
    secret = new_gateway_secret()
    tenant = MARKETPLACE_TENANT_ID
    assert replica.gateway_by_secret(tenant, secret) is None
    gateway_id = register(HypermeshStore(persist), secret)
    assert gateway_id == declared_id
    assert replica.gateway_by_secret(tenant, secret).id == declared_id
    assert replica.gateway_by_secret(uuid.uuid4(), secret) is None
    assert secret not in str(persist.snapshot())
    before = persist.snapshot()
    assert register(HypermeshStore(persist), secret) == declared_id
    with pytest.raises(ValueError, match="conflicts"):
        register(HypermeshStore(persist), new_gateway_secret())
    assert persist.snapshot() == before


def test_reject_undeclared_scope_and_invalid_input(production, monkeypatch):
    persist, _ = production
    store = HypermeshStore(persist)
    with pytest.raises(ValueError):
        register(store, "invalid")
    for key in ("MARKETPLACE_TENANT_ID", "HYPERMESH_DEPLOYMENT_TIER", "HYPERMESH_PRIMARY_GATEWAY_ID"):
        with monkeypatch.context() as env:
            env.delenv(key)
            with pytest.raises(ValueError):
                register(store, new_gateway_secret())
    assert not store.gateways_for(MARKETPLACE_TENANT_ID)


def test_fixture_cannot_supply_the_production_credential(production, monkeypatch):
    from datetime import UTC, datetime

    from hypermesh_service.domain.models import (
        GatewayRecord,
        PlaneRole,
        gateway_secret_prefix,
        hash_gateway_secret,
    )
    from hypermesh_service.platform_identity import FYBER_TEST_GATEWAY_ID

    persist, declared_id = production
    secret = new_gateway_secret()
    store = new_seeded_store(persist)
    assert FYBER_TEST_GATEWAY_ID not in store.gateways_for(MARKETPLACE_TENANT_ID)
    store.gateways_for(MARKETPLACE_TENANT_ID)[FYBER_TEST_GATEWAY_ID] = GatewayRecord(
        id=FYBER_TEST_GATEWAY_ID,
        tenant_id=MARKETPLACE_TENANT_ID,
        name="fyber-test-gateway",
        secret_hash=hash_gateway_secret(secret),
        credential_prefix=gateway_secret_prefix(secret),
        role=PlaneRole.GATEWAY,
        created_at=datetime.now(UTC),
    )
    with pytest.raises(ValueError, match="TEST"):
        register(store, secret)
    registered = register(store, new_gateway_secret())
    assert registered == declared_id
    assert store.gateways_for(MARKETPLACE_TENANT_ID)[FYBER_TEST_GATEWAY_ID].secret_hash == hash_gateway_secret(secret)


@pytest.mark.parametrize("key", [
    "DATABASE_URL",
    "HYPERMESH_GATEWAY_SERVICE_SECRET",
    "MARKETPLACE_TENANT_ID",
    "HYPERMESH_DEPLOYMENT_TIER",
    "HYPERMESH_PRIMARY_GATEWAY_ID",
])
@pytest.mark.parametrize("value", [None, "invalid-private-value"])
def test_command_reports_setting_name_only(production, monkeypatch, key, value):
    from hypermesh_service.register_gateway import main

    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/plane")
    monkeypatch.setenv("HYPERMESH_GATEWAY_SERVICE_SECRET", new_gateway_secret())
    if value is None:
        monkeypatch.delenv(key)
    else:
        monkeypatch.setenv(key, value)
    with pytest.raises(SystemExit) as error:
        main()
    assert str(error.value) == f"Missing or invalid {key}"