import uuid

import pytest

from hypermesh_service.domain.models import new_gateway_secret
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID
from hypermesh_service.register_gateway import register
from hypermesh_service.store import HypermeshStore, new_seeded_store


@pytest.fixture
def production(monkeypatch):
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "production")
    monkeypatch.setenv("MARKETPLACE_TENANT_ID", str(MARKETPLACE_TENANT_ID))
    monkeypatch.delenv("HYPERMESH_PRIMARY_GATEWAY_ID", raising=False)
    return MemoryPersistSession()


def test_existing_replica_sees_registration_without_rotation(production):
    replica = HypermeshStore(production)
    secret = new_gateway_secret()
    tenant = MARKETPLACE_TENANT_ID
    assert replica.gateway_by_secret(tenant, secret) is None
    gateway_id = register(HypermeshStore(production), secret)
    assert replica.gateway_by_secret(tenant, secret).id == gateway_id
    assert replica.gateway_by_secret(uuid.uuid4(), secret) is None
    assert secret not in str(production.snapshot())
    before = production.snapshot()
    assert register(HypermeshStore(production), secret) == gateway_id
    with pytest.raises(ValueError, match="conflicts"):
        register(HypermeshStore(production), new_gateway_secret())
    assert production.snapshot() == before


def test_reject_undeclared_scope_and_invalid_input(production, monkeypatch):
    store = HypermeshStore(production)
    with pytest.raises(ValueError):
        register(store, "invalid")
    for key in ("MARKETPLACE_TENANT_ID", "HYPERMESH_DEPLOYMENT_TIER"):
        with monkeypatch.context() as env:
            env.delenv(key)
            with pytest.raises(ValueError):
                register(store, new_gateway_secret())
    assert not store.gateways_for(MARKETPLACE_TENANT_ID)


def test_fixture_cannot_supply_the_production_credential(production, monkeypatch):
    from hypermesh_service.platform_identity import FYBER_TEST_GATEWAY_ID

    secret = new_gateway_secret()
    monkeypatch.setenv("HYPERMESH_GATEWAY_SERVICE_SECRET", secret)
    store = new_seeded_store(production)
    with pytest.raises(ValueError, match="TEST"):
        register(store, secret)
    original = store.gateways_for(MARKETPLACE_TENANT_ID)[FYBER_TEST_GATEWAY_ID]
    assert register(store, new_gateway_secret()) != FYBER_TEST_GATEWAY_ID
    assert store.gateways_for(MARKETPLACE_TENANT_ID)[FYBER_TEST_GATEWAY_ID] == original


@pytest.mark.parametrize("key", [
    "DATABASE_URL", "HYPERMESH_GATEWAY_SERVICE_SECRET", "MARKETPLACE_TENANT_ID", "HYPERMESH_DEPLOYMENT_TIER",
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
