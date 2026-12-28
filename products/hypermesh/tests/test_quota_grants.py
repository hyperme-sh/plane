from uuid import uuid4

import psycopg
import pytest
from fastapi import HTTPException
from psycopg.sql import Identifier, SQL
from sqlalchemy.engine import make_url

from controlplane_accounting import AccountingError, Mutation, Quantity, Scope
from controlplane_accounting.backends import InternalBackend
from controlplane_accounting.repository import PostgresRepository
from controlplane_identity.security.tenant_session_jwt import mint_tenant_session_jwt
from hypermesh_service.accounting import LeaseAccounting, accounting_database_url
from hypermesh_service.quota_grants import QuotaGrants
from hypermesh_service.schema_startup import ensure_accounting_grant_schema

PATH = "/api/v1/hypermesh/accounting/grants"
pytestmark = pytest.mark.asyncio


@pytest.fixture
def app(event_sink, contract_client, program_client, monkeypatch):
    monkeypatch.setattr("hypermesh_service.payment_client.billing_available", lambda: False)
    from hypermesh_service import app as service

    monkeypatch.setattr(service, "billing_available", lambda: False)
    return service.create_app(
        test_event_sink=event_sink,
        enable_db_middleware=False,
        contract_client=contract_client,
        program_client=program_client,
        accounting=LeaseAccounting(None, mode="internal"),
    )


def grant_headers(tenant, *, subject="operator-a", permissions=("operator:resolve",), **claims):
    token = mint_tenant_session_jwt(
        claims={"sub": subject, "azp": "hypermesh-native", **claims},
        tenant_id=tenant,
        extra_permissions=list(permissions),
    )
    return {"Authorization": f"Bearer {token}", "X-Tenant-ID": str(tenant), "Idempotency-Key": "case-1"}


def grant_body(target, *, kind="user", amount=3600000, reason="Initial allocation"):
    return {
        "scope": {"kind": kind, "id": str(target)},
        "quantity": {"amount": amount, "unit": "milliseconds"},
        "reason": reason,
    }


async def test_rejects_renters_and_machine_principals(http_client, tenant_a, tenant_headers):
    body = grant_body(uuid4())
    renter = grant_headers(tenant_a, permissions=())
    service_session = grant_headers(tenant_a, account_type="service")
    credential_cases = (
        ({}, 401),
        ({"Authorization": "Bearer invalid", "X-Tenant-ID": str(tenant_a)}, 401),
        (renter, 403),
        (service_session, 403),
        (dict(tenant_headers), 403),
        (grant_headers(tenant_a) | {"X-Api-Key": "machine-credential"}, 403),
        (grant_headers(tenant_a) | {"X-Tenant-ID": str(uuid4())}, 403),
    )
    for headers, status in credential_cases:
        result = await http_client.post(PATH, headers={"Idempotency-Key": "case-1", **headers}, json=body)
        assert result.status_code == status, result.text


@pytest.mark.parametrize("mode", ["none", "http"])
async def test_refuses_non_internal_modes(http_client, app, tenant_a, mode):
    app.state.hm_store.accounting = LeaseAccounting(None, mode=mode)
    response = await http_client.post(PATH, headers=grant_headers(tenant_a), json=grant_body(uuid4()))
    assert response.status_code == 409, response.text


@pytest.mark.parametrize("amount", [-1, 2**63, 1.0, True, "1"])
async def test_grant_quantity_is_a_bounded_json_integer(http_client, tenant_a, amount):
    response = await http_client.post(
        PATH, headers=grant_headers(tenant_a), json=grant_body(uuid4(), amount=amount),
    )
    assert response.status_code == 422, response.text


async def test_grant_reason_is_required(http_client, tenant_a):
    response = await http_client.post(
        PATH, headers=grant_headers(tenant_a), json=grant_body(uuid4(), reason="  "),
    )
    assert response.status_code == 422, response.text


async def test_grant_audit_and_lease_funding_share_the_internal_ledger(
    http_client, app, tenant_a, postgres_sync_url, contract_client, monkeypatch,
):
    from conftest import CATALOG_LLAMA_8B, DEFAULT_RENTER_SUB, allow_p2_checkout
    from host_fixture import FYBER_AGX_DEVICE_ID
    from hypermesh_service import leases
    from hypermesh_service.domain.models import LeaseCreate

    store = app.state.hm_store
    allow_p2_checkout(store)
    device = store.devices_for(tenant_a)[FYBER_AGX_DEVICE_ID]

    async def select_host(*args):
        return device

    async def retain_funded_offer(store, paid, payment):
        return paid

    monkeypatch.setattr(leases, "pick_device_with_grace", select_host)
    monkeypatch.setattr(leases, "_start_authorized_lease", retain_funded_offer)

    async def offer():
        return await leases.create_offered_lease(
            store, None, tenant_id=tenant_a, authorization=None, contract=contract_client,
            body=LeaseCreate(
                request_id=uuid4(), kind="p2_loaded_model", catalog_id=CATALOG_LLAMA_8B,
                renter_user_id=DEFAULT_RENTER_SUB, reserved_hours=1,
            ),
        )

    base_dsn = accounting_database_url({}, postgres_sync_url)
    schema = "quota_grant_" + uuid4().hex
    scoped_url = make_url(postgres_sync_url).update_query_dict({"options": f"-csearch_path={schema}"})
    scoped_dsn = accounting_database_url({}, scoped_url.render_as_string(hide_password=False))
    async with await psycopg.AsyncConnection.connect(base_dsn, autocommit=True) as admin:
        await admin.execute(SQL("CREATE SCHEMA {}").format(Identifier(schema)))
        try:
            await _assert_grant_and_offer(http_client, app, tenant_a, scoped_dsn, DEFAULT_RENTER_SUB, offer)
        finally:
            await admin.execute(SQL("DROP SCHEMA {} CASCADE").format(Identifier(schema)))


async def _assert_grant_and_offer(http_client, app, tenant, dsn, renter, offer):
    from sqlalchemy import create_engine

    repo = PostgresRepository(dsn)
    await repo.initialize()
    engine = create_engine(make_url(dsn).set(drivername="postgresql+psycopg"))
    try:
        ensure_accounting_grant_schema(engine)
        ensure_accounting_grant_schema(engine)
    finally:
        engine.dispose()
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as db:
        await db.execute(
            "CREATE FUNCTION refuse_quota_write() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN RAISE EXCEPTION 'injected write failure'; END; $$",
        )
        await db.execute(
            "CREATE TRIGGER refuse_quota_write BEFORE UPDATE ON accounting_scope_state "
            "FOR EACH ROW EXECUTE FUNCTION refuse_quota_write()",
        )

    lease_backend = InternalBackend(repo, authorize=lambda scope, op: op != "grant",
                                    reservation_ttl=32 * 86400)
    app.state.hm_store.accounting = LeaseAccounting(lease_backend, mode="internal")
    app.state.quota_grants = QuotaGrants(dsn)
    headers = grant_headers(tenant)
    grant = grant_body(renter)
    failed = await http_client.post(PATH, headers=headers, json=grant)
    assert failed.status_code == 503, failed.text
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as db:
        for table in ("hypermesh_accounting_grant_audit", "accounting_scope_state"):
            count = await db.execute(SQL("SELECT count(*) FROM {}").format(Identifier(table)))
            assert await count.fetchone() == (0,)
        await db.execute("DROP TRIGGER refuse_quota_write ON accounting_scope_state")

    with pytest.raises(HTTPException) as unfunded:
        await offer()
    assert unfunded.value.status_code == 422
    assert "quota_exceeded" in unfunded.value.detail
    with pytest.raises(AccountingError, match="forbidden"):
        await lease_backend.grant(Mutation(Scope(str(tenant), renter), "lease-path"), Quantity(3600000, "milliseconds"))

    accepted = await http_client.post(PATH, headers=headers, json=grant)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["available"] == {"amount": 3600000, "unit": "milliseconds"}
    funded = await offer()
    assert funded.accounting_ref
    assert funded.funding_state == "funded"

    replay = await http_client.post(PATH, headers=grant_headers(tenant, subject="operator-b"), json=grant)
    assert replay.status_code == 200
    assert replay.json() == accepted.json()
    org = uuid4()
    for changed in (grant_body(renter, reason="Changed"), grant_body(renter, amount=1), grant_body(org, kind="organization")):
        conflict = await http_client.post(PATH, headers=headers, json=changed)
        assert conflict.status_code == 409, conflict.text

    org_grant = await http_client.post(
        PATH, headers=headers | {"Idempotency-Key": "organization"}, json=grant_body(org, kind="organization"),
    )
    assert org_grant.status_code == 200, org_grant.text
    assert org_grant.json()["scope"]["subject_id"] == f"org:{org}"
    async with await psycopg.AsyncConnection.connect(dsn) as db:
        rows = await db.execute("SELECT actor, reason FROM hypermesh_accounting_grant_audit ORDER BY created_at")
        assert await rows.fetchall() == [("operator-a", "Initial allocation")] * 2

    tokens = grant_body(org, kind="organization", amount=200)
    tokens["quantity"]["unit"] = "tokens"
    conflict = await http_client.post(PATH, headers=headers | {"Idempotency-Key": "organization"}, json=tokens)
    assert conflict.status_code == 409
    for _ in range(2):
        funded = await http_client.post(PATH, headers=headers | {"Idempotency-Key": "ai-tokens"}, json=tokens)
        assert funded.status_code == 200, funded.text
        assert funded.json()["available"] == tokens["quantity"]
    scope = Scope(str(tenant), f"org:{org}")
    assert (await lease_backend.balance(scope, "tokens")).available.amount == 200
    assert (await lease_backend.balance(scope, "milliseconds")).available.amount == 3600000


async def test_internal_organization_reads_follow_current_lease_authority(http_client, app, tenant_a, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    organization = uuid4()
    user = uuid4()
    monkeypatch.setenv("USER_SCOPED_AUTHORITY_REQUIRED", "1")
    authority = AsyncMock(return_value=SimpleNamespace(organization_id=organization, user_id=user))
    monkeypatch.setattr("hypermesh_service.organization_authority.billing_context", authority)
    scope = {"tenant_id": str(tenant_a), "subject_id": f"org:{organization}"}
    quota = {"amount": 3600000, "unit": "milliseconds"}
    backend = SimpleNamespace(
        capabilities=AsyncMock(return_value={"scope": scope, "units": ["milliseconds"], "operations": ["reserve", "balance"]}),
        balance=AsyncMock(return_value={"scope": scope, "available": quota, "reserved": quota, "consumed": quota}),
    )
    app.state.hm_store.accounting = LeaseAccounting(backend, mode="internal")
    headers = grant_headers(tenant_a, subject=str(user), permissions=())
    path = f"/api/v1/hypermesh/accounting/organizations/{organization}"
    assert (await http_client.get(path + "/capabilities", headers=headers)).json()["operations"] == ["reserve", "balance"]
    assert (await http_client.get(path + "/balance?unit=milliseconds", headers=headers)).json()["available"] == quota

    foreign = f"/api/v1/hypermesh/accounting/organizations/{uuid4()}/balance?unit=milliseconds"
    assert (await http_client.get(foreign, headers=headers)).status_code == 403
    assert (await http_client.get(path + "/balance?unit=usd", headers=headers)).status_code == 422
    assert (await http_client.get(path + "/balance?unit=milliseconds")).status_code in (400, 401)
    assert backend.balance.await_count == 1
