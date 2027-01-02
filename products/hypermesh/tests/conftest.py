from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID

import uuid
from types import SimpleNamespace

import pytest

pytest_plugins = ["registration_postgres"]

from api.core import config as api_config
from api.infrastructure.security import keycloak_jwt as kc_jwt

from hypermesh_service.contract_client import FakeContractClient
from hypermesh_service.payment_client import FakePaymentClient
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)

_PRODUCTION_GATEWAY_ENV = {
    "HYPERMESH_PRODUCTION_WG_ENDPOINT": "wireguard.example.com:51820",
    "HYPERMESH_PRODUCTION_WG_OVERLAY": "10.78.0.0/24",
}


def ensure_production_gateway_env(monkeypatch: pytest.MonkeyPatch, gateway_id: uuid.UUID | None = None) -> uuid.UUID:
    """Minimal production WireGuard settings for tests that set deployment tier production."""

    declared = gateway_id or uuid.uuid4()
    monkeypatch.setenv("HYPERMESH_PRIMARY_GATEWAY_ID", str(declared))
    for key, value in _PRODUCTION_GATEWAY_ENV.items():
        monkeypatch.setenv(key, value)
    return declared


@pytest.fixture(autouse=True)
def _explicit_test_take_rates(monkeypatch):
    # Existing arithmetic fixtures use 8%; production rates come from Infra.
    monkeypatch.setenv("HYPERMESH_TAKE_BPS_P1", "800")
    monkeypatch.setenv("HYPERMESH_TAKE_BPS_P2", "800")


@pytest.fixture(autouse=True)
def _heartbeat_grace_off_unless_a_test_opts_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """Plane-boot grace must not add a 35s wait to unrelated tests.

    A test that covers the restart window calls ``set_process_started_at``
    and sets ``HYPERMESH_HEARTBEAT_GRACE_WAIT_S``.
    """

    from datetime import UTC, datetime, timedelta

    from hypermesh_service.heartbeat_grace import reset_grace_waiters, set_process_started_at

    reset_grace_waiters()
    set_process_started_at(datetime.now(UTC) - timedelta(days=1))
    monkeypatch.setenv("HYPERMESH_HEARTBEAT_GRACE_WAIT_S", "0")


@pytest.fixture(autouse=True)
def _clear_operator_bans() -> None:
    from api.domain.operator.audit import operator_audit
    from api.domain.operator.bans import ban_book

    ban_book().clear()
    operator_audit().clear()
    yield
    ban_book().clear()
    operator_audit().clear()


@pytest.fixture
def real_host_authority():
    """Select the production transport for authority contract tests."""


@pytest.fixture(autouse=True)
def owner_bans(request, monkeypatch):
    """Control the remote ban answers used by Plane tests."""
    from hypermesh_service import identity_authority

    bans = set()
    lookup = identity_authority._host_lookup

    async def lookup_with_ban_fixture(tenant, operation, **payload):
        if operation != "bans" or identity_authority._host_selected():
            return await lookup(tenant, operation, **payload)
        banned = any(
            (tenant, kind, uuid.UUID(subject)) in bans
            for kind in ("user", "group", "device")
            for subject in payload[kind + "s"]
        )
        return SimpleNamespace(banned=banned)

    if "real_host_authority" not in request.fixturenames:
        monkeypatch.setattr(identity_authority, "_host_lookup", lookup_with_ban_fixture)
    return bans


@pytest.fixture(autouse=True)
def _clear_keycloak_validator_cache() -> None:
    kc_jwt._validator_singleton.cache_clear()
    yield
    kc_jwt._validator_singleton.cache_clear()


def _install_placeholder_lab_fixture(store, before) -> None:
    """Test-only lab box. Production seed has no argument and no env that does this."""

    from datetime import UTC, datetime

    from hypermesh_service.domain.models import LoadedInstanceState, PathBState, SellState
    from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)

    devices = store.devices_for(MARKETPLACE_TENANT_ID)
    row = devices.get(FYBER_AGX_DEVICE_ID)
    if row is None:
        from hypermesh_service.domain.models import Device, PathAAttest
        from host_fixture import FYBER_HOST_ORG_ID, FYBER_AGX_SERIAL, FYBER_USDC_PUBKEY
        row = Device(
            id=FYBER_AGX_DEVICE_ID, tenant_id=MARKETPLACE_TENANT_ID,
            class_id="agx-large", host_org_id=FYBER_HOST_ORG_ID, serial=FYBER_AGX_SERIAL,
            path_a=PathAAttest(sku="AGX Orin 64GB", vendor="NVIDIA", module="AGX Orin 64GB",
                              intake_result="accepted", identity="synthetic"),
            usdc_pubkey=FYBER_USDC_PUBKEY, created_at=datetime.now(UTC),
        )
    if before is None:
        devices[row.id] = row.model_copy(
            update={
                "path_b_state": PathBState.GREEN,
                "loaded_instance_state": LoadedInstanceState.GREEN,
                "loaded_catalog_id": CATALOG_LLAMA_8B,
                "enrolled": True,
                "enroll_token_prefix": "seedagx0",
                "lab": True,
                "sell_state": SellState.NA,
                "last_path_b_at": datetime.now(UTC),
            }
        )
        return
    devices[row.id] = row.model_copy(
        update={
            "lab": True,
            "enrolled": True,
            "sell_state": before.sell_state,
        }
    )


@pytest.fixture(autouse=True)
def _placeholder_lab_fixture(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Existing soak tests still need FYBER-AGX-ORIN-64-001 as a lab box.

    The deployable seed never builds that shape. Tests marked production_seed
    see the retired placeholder instead.
    """

    if request.node.get_closest_marker("production_seed"):
        return
    from hypermesh_service import seed as seed_mod
    from hypermesh_service import store as store_mod

    real = seed_mod.seed_marketplace

    def wrapped(store):
        before = store.devices_for(MARKETPLACE_TENANT_ID).get(FYBER_AGX_DEVICE_ID)
        real(store)
        from hypermesh_service.tunnels import generate_wg_keypair
        for key, gateway in list(store.gateways_for(MARKETPLACE_TENANT_ID).items()):
            store.gateways_for(MARKETPLACE_TENANT_ID)[key] = gateway.model_copy(update={"wg_public_key": generate_wg_keypair()[1]})
        _install_placeholder_lab_fixture(store, before)

    monkeypatch.setattr(seed_mod, "seed_marketplace", wrapped)
    monkeypatch.setattr(store_mod, "seed_marketplace", wrapped)


@pytest.fixture(autouse=True)
def _market_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIUDITOR_REQUIRED_WRITER", "market")


@pytest.fixture(autouse=True)
def _internal_settle_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both tokens default to empty (fail closed), so tests configure their own."""

    monkeypatch.setattr(
        api_config.settings, "hypermesh_internal_token", "test-hypermesh-internal-token"
    )
    monkeypatch.setattr(
        api_config.settings, "payment_internal_token", "test-payment-internal-token"
    )
    monkeypatch.setattr(
        api_config.settings,
        "api_key_exchange_jwt_secret",
        "test-api-key-exchange-secret-min-32-chars!!",
    )
    monkeypatch.setattr(
        api_config.settings, "api_keys_internal_token", "test-api-keys-internal-token"
    )


@pytest.fixture
def event_sink() -> list:
    return []


@pytest.fixture
def payment_client() -> FakePaymentClient:
    return FakePaymentClient()


@pytest.fixture
def contract_client() -> FakeContractClient:
    return FakeContractClient()


@pytest.fixture
def program_client():
    from hypermesh_service.program_client import LocalProgramClient

    return LocalProgramClient()


@pytest.fixture
def app(event_sink, payment_client, contract_client, program_client, monkeypatch):
    monkeypatch.setattr(
        api_config.settings,
        "database_url",
        "postgresql+asyncpg://x:x@localhost:1/x",
    )
    monkeypatch.delenv("HYPERMESH_PAYMENT_PROVIDER_URL", raising=False)
    monkeypatch.setattr(api_config.settings, "service_name", "hypermesh-service-test")

    from hypermesh_service.app import create_app

    return create_app(
        test_event_sink=event_sink,
        enable_db_middleware=False,
        payment_client=payment_client,
        contract_client=contract_client,
        program_client=program_client,
    )


@pytest.fixture
async def http_client(app):
    import httpx
    from asgi_lifespan import LifespanManager

    async with LifespanManager(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client


@pytest.fixture
def tenant_a() -> uuid.UUID:
    return MARKETPLACE_TENANT_ID


@pytest.fixture
def tenant_b() -> uuid.UUID:
    return uuid.UUID("11111111-2222-3333-4444-555555555555")


DEFAULT_RENTER_SUB = "11111111-1111-1111-1111-111111111111"


# Host grants by session subject. The in-memory app has no database, so the
# durable owner lookup is replaced with this map. The default session holds
# the seeded host organization's grant; tests add or remove subjects.
@pytest.fixture(autouse=True)
def host_grants(monkeypatch):
    from fastapi import HTTPException
    from host_fixture import FYBER_HOST_ORG_ID

    from hypermesh_service import device_access

    grants = {DEFAULT_RENTER_SUB: FYBER_HOST_ORG_ID}

    async def lookup(tenant_id, claims):
        org = grants.get(str(claims.get("sub")))
        if org is None:
            raise HTTPException(403, "An active host membership is required; complete the host grant")
        return org

    monkeypatch.setattr(device_access, "session_host_org", lookup)
    return grants


@pytest.fixture(autouse=True)
def _legacy_checkout_rows_pass_the_gate(request, monkeypatch):
    """Lease tests that are not about the catalog gate still reach placement.

    The positive rate is a fixture. It is not bench evidence.
    """

    if request.node.get_closest_marker("catalog_gate"):
        return
    from hypermesh_service.domain.models import LeaseKind
    from hypermesh_service.interfaces.api import routes as api_routes
    from hypermesh_service.leases import create_offered_lease

    async def _wrapped(store, payment, **kwargs):
        body = kwargs["body"]
        if body.kind is not LeaseKind.P1_HARDWARE and body.catalog_id:
            allow_p2_checkout(store, body.catalog_id)
        return await create_offered_lease(store, payment, **kwargs)

    monkeypatch.setattr(api_routes, "create_offered_lease", _wrapped)


def allow_p2_checkout(store, catalog_id: str = CATALOG_LLAMA_8B) -> None:
    """In-memory gate fixture so a test can reach placement or payment.

    A missing positive rate blocks checkout. This does not write bench
    evidence and it does not change the seed.
    """

    catalog = store.catalog_for(MARKETPLACE_TENANT_ID)
    row = catalog[catalog_id]
    rate = row.tokens_per_sec
    if not isinstance(rate, (int, float)) or isinstance(rate, bool) or rate <= 0:
        rate = 1
    catalog[catalog_id] = row.model_copy(update={"certified": True, "tokens_per_sec": rate})


def tenant_session_headers(
    tenant_id: uuid.UUID,
    *,
    sub: str = DEFAULT_RENTER_SUB,
    extra_roles: list[str] | None = None,
    permissions: list[str] | None = None,
) -> dict[str, str]:
    from api.infrastructure.security.tenant_session_jwt import mint_tenant_session_jwt

    roles = extra_roles if extra_roles is not None else ["renter"]
    claims: dict[str, object] = {
        "sub": sub,
        "email": "renter@example.com",
        "realm_access": {"roles": roles},
        "groups": roles,
        "scope": "openid",
    }
    if permissions:
        claims["permissions"] = permissions
    token = mint_tenant_session_jwt(
        claims=claims,
        tenant_id=tenant_id,
        extra_roles=roles,
    )
    return {
        "X-Tenant-ID": str(tenant_id),
        "Authorization": f"Bearer {token}",
    }


NETWORK_ADMIN_SUB = "22222222-2222-2222-2222-222222222222"


def as_operator(headers: dict[str, str]) -> dict[str, str]:
    """A host support session (operator:support) for the same tenant.

    Device creation and enroll tokens are owner-only. Tests that register
    boxes for arbitrary host organizations do it as an operator.
    """

    return tenant_session_headers(
        uuid.UUID(headers["X-Tenant-ID"]),
        sub=NETWORK_ADMIN_SUB,
        extra_roles=["admin"],
        permissions=["operator:support"],
    )


def internal_settle_headers(tenant_id: uuid.UUID) -> dict[str, str]:
    from api.core.config import settings

    return {
        "X-Tenant-ID": str(tenant_id),
        "X-Internal-Token": settings.hypermesh_internal_token,
    }


def gateway_mint_headers(tenant_id: uuid.UUID) -> dict[str, str]:
    """POST /internal/gateways. Not a tenant-session JWT."""

    return internal_settle_headers(tenant_id)


@pytest.fixture
def tenant_headers(tenant_a: uuid.UUID) -> dict[str, str]:
    return tenant_session_headers(tenant_a)


def agent_headers(tenant_headers: dict[str, str], secret: str) -> dict[str, str]:
    return {**tenant_headers, "Authorization": f"Bearer {secret}"}


async def enroll_seed_secret(http_client, tenant_headers: dict[str, str]) -> str:
    issued = await http_client.post(
        f"/api/v1/hypermesh/devices/{FYBER_AGX_DEVICE_ID}/enroll-token",
        headers=tenant_headers,
    )
    assert issued.status_code == 200, issued.text
    enrolled = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={"enroll_token": issued.json()["enroll_token"]},
    )
    assert enrolled.status_code == 200, enrolled.text
    secret = enrolled.json()["device_secret"]
    assert secret.startswith("hm_dev_")
    return secret


@pytest.fixture(autouse=True)
def _published_payloads_follow_wire_contracts(monkeypatch):
    """Validate actual application publications without enabling a live transport."""
    from api.infrastructure.messaging.tenant_event_publisher import NoOpTenantEventPublisher
    from controlplane_events.contracts import validate_event_envelope
    from controlplane_events.envelope import ControlPlaneEventEnvelope
    original = NoOpTenantEventPublisher.publish
    async def checked(self, **kwargs):
        validate_event_envelope(ControlPlaneEventEnvelope(service='contract-test', **kwargs))
        return await original(self, **kwargs)
    monkeypatch.setattr(NoOpTenantEventPublisher, 'publish', checked)


def mark_reserved_window_delivered(app, tenant_headers, lease_id):
    """Give lifecycle fixtures a delivered hour before calling /complete."""
    from datetime import UTC, datetime, timedelta

    tenant = uuid.UUID(tenant_headers["X-Tenant-ID"])
    store = app.state.hm_store
    row = store.leases_for(tenant)[uuid.UUID(str(lease_id))]
    window_end = min(datetime.now(UTC), row.contract_until) if row.contract_until else datetime.now(UTC)
    start = window_end - timedelta(hours=row.reserved_hours, seconds=1)
    store.leases_for(tenant)[row.id] = row.model_copy(update={
        "activated_at": start, "created_at": min(row.created_at, start - timedelta(seconds=1)),
    })


@pytest.fixture(autouse=True)
def _ticket_secret_file(monkeypatch, tmp_path_factory):
    import base64
    from datetime import UTC, datetime, timedelta
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    seed = bytes(range(32))
    path = tmp_path_factory.mktemp("ticket-key") / "secret"
    path.write_bytes(base64.b64encode(seed))
    monkeypatch.setenv("HYPERMESH_TICKET_ED25519_PRIVATE_KEY_FILE", str(path))
    monkeypatch.setenv("HYPERMESH_TICKET_ED25519_PUBLIC_KEY", base64.b64encode(Ed25519PrivateKey.from_private_bytes(seed).public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode())
    monkeypatch.delenv("HYPERMESH_DEV", raising=False)
