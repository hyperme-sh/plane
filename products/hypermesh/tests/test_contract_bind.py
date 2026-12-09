"""A settled lease payment auto-signs a Contract. The HMAC ticket cites contract_id."""

from __future__ import annotations

import uuid

import httpx
import pytest

from hypermesh_service.aiuditor_writer import ROLE_HEADER, WRITER_MISMATCH
from hypermesh_service.contract_client import (
    CODE_AIUDITOR_AUTH,
    CODE_AIUDITOR_BAD_RESPONSE,
    CODE_AIUDITOR_FULFILL_REJECTED,
    CODE_AIUDITOR_TOKEN_UNSET,
    CODE_AIUDITOR_UNREACHABLE,
    CODE_AIUDITOR_WRITER_MISMATCH,
    HttpContractClient,
    resolve_contract_client,
)
from hypermesh_service.seed import (CATALOG_LLAMA_8B, FYBER_TEST_GATEWAY_ID, MARKETPLACE_TENANT_ID)
from hypermesh_service.ticket import honor_ticket
from conftest import DEFAULT_RENTER_SUB, agent_headers, enroll_seed_secret
from test_lease_ticket import _activate, _gateway_headers, _offer_and_pay


@pytest.mark.asyncio
async def test_checkout_auto_signs_and_ticket_cites_contract(
    http_client, tenant_headers, contract_client
):
    renter = uuid.uuid4()
    lease = await _offer_and_pay(http_client, tenant_headers, renter=renter)
    assert lease["contract_id"]
    assert contract_client.calls
    assert contract_client.calls[0]["lease_id"] == uuid.UUID(lease["id"])
    assert contract_client.calls[0]["contract_id"] is None
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    await _activate(http_client, tenant_headers, lease["id"], headers)
    gateway_headers, _ = await _gateway_headers(http_client, tenant_headers)
    pulled = await http_client.get(
        "/api/v1/hypermesh/gateway/tickets",
        headers=gateway_headers,
    )
    honored = honor_ticket(
        pulled.json()["tickets"][0]["ticket"], gateway_id=FYBER_TEST_GATEWAY_ID
    )
    assert honored.contract_id == uuid.UUID(lease["contract_id"])


@pytest.mark.asyncio
async def test_checkout_uses_a_human_signed_contract_id(
    http_client, tenant_headers, contract_client
):
    signed = uuid.uuid4()
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()),
            "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B,
            "renter_user_id": DEFAULT_RENTER_SUB,
            "reserved_hours": 1,
            "contract_id": str(signed),
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["contract_id"] == str(signed)
    assert contract_client.calls[-1]["contract_id"] == signed


@pytest.mark.asyncio
async def test_checkout_refuses_when_contract_fulfill_fails(
    http_client, tenant_headers, contract_client
):
    contract_client.fail = True
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()),
            "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B,
            "renter_user_id": DEFAULT_RENTER_SUB,
            "reserved_hours": 1,
        },
    )
    assert created.status_code == 503
    body = created.json()
    assert body["code"] == CODE_AIUDITOR_FULFILL_REJECTED
    assert body["detail"] == "aiuditor fulfill rejected the checkout contract"
    assert set(body) == {"detail", "code"}
    listed = await http_client.get(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
    )
    assert len(listed.json()) == 1
    assert listed.json()[0]["status"] == "offered"
    assert "creation_intent" not in listed.json()[0]


_AIUDITOR_BASE = "http://aiuditor-service:8000"
_AIUDITOR_TOKEN = "super-secret-internal-token"


def _lease_body() -> dict[str, object]:
    return {"request_id": str(uuid.uuid4()),
        "kind": "p2_loaded_model",
        "catalog_id": CATALOG_LLAMA_8B,
        "renter_user_id": DEFAULT_RENTER_SUB,
        "reserved_hours": 1,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "code", "detail"),
    [
        ("auth", CODE_AIUDITOR_AUTH, "aiuditor auth failed"),
        ("unreachable", CODE_AIUDITOR_UNREACHABLE, "aiuditor unreachable"),
        ("writer", CODE_AIUDITOR_WRITER_MISMATCH, "aiuditor writer mismatch"),
        ("association", CODE_AIUDITOR_BAD_RESPONSE, "aiuditor returned an unusable body"),
    ],
)
async def test_lease_route_hides_http_contract_failures(
    http_client, tenant_headers, app, case: str, code: str, detail: str
):
    upstream = "upstream-body-marker"

    def handler(request: httpx.Request) -> httpx.Response:
        if case == "unreachable":
            raise httpx.ConnectError(
                f"connect failed {_AIUDITOR_BASE}/api/v1/aiuditor/meta {upstream}"
            )
        if case == "auth":
            return httpx.Response(
                401,
                json={"detail": upstream, "token": _AIUDITOR_TOKEN},
            )
        if request.url.path.endswith("/meta"):
            return httpx.Response(
                200,
                json={
                    "role": "operator",
                    "writer": "market" if case == "association" else "private",
                    "parent": False,
                    "note": upstream,
                },
            )
        return httpx.Response(201, json={"id": str(uuid.uuid4()), "note": upstream})

    app.state.contract_client = HttpContractClient(
        _AIUDITOR_BASE,
        internal_token=_AIUDITOR_TOKEN,
        expected_rail="operator-payment",
        transport=httpx.MockTransport(handler),
    )
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_lease_body(),
    )
    assert created.status_code == 503
    body = created.json()
    assert set(body) == {"detail", "code"}
    assert body["code"] == code
    assert body["detail"] == detail
    rendered = created.text
    assert _AIUDITOR_TOKEN not in rendered
    assert "aiuditor-service" not in rendered
    assert _AIUDITOR_BASE not in rendered
    assert upstream not in rendered
    listed = await http_client.get("/api/v1/hypermesh/leases", headers=tenant_headers)
    assert len(listed.json()) == 1
    assert listed.json()[0]["status"] == "offered"
    assert "creation_intent" not in listed.json()[0]


@pytest.mark.asyncio
async def test_market_refuses_operator_aiuditor_hop(http_client, tenant_headers):
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers={**tenant_headers, ROLE_HEADER: "operator"},
        json={"request_id": str(uuid.uuid4()),
            "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B,
            "renter_user_id": DEFAULT_RENTER_SUB,
            "reserved_hours": 1,
        },
    )
    assert created.status_code == 403
    assert created.json()["detail"] == WRITER_MISMATCH


@pytest.mark.asyncio
async def test_internal_can_suspend_a_live_lease(
    http_client, tenant_headers
):
    from conftest import internal_settle_headers

    renter = uuid.uuid4()
    lease = await _offer_and_pay(http_client, tenant_headers, renter=renter)
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    await _activate(http_client, tenant_headers, lease["id"], headers)
    parked = await http_client.post(
        "/api/v1/hypermesh/internal/lease-violate",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={"lease_id": lease["id"], "action": "suspend", "reason": "policy_deny"},
    )
    assert parked.status_code == 200, parked.text
    assert parked.json()["status"] == "suspended"
    gateway_headers, _ = await _gateway_headers(http_client, tenant_headers)
    pulled = await http_client.get(
        "/api/v1/hypermesh/gateway/tickets",
        headers=gateway_headers,
    )
    assert pulled.json()["tickets"] == []


@pytest.mark.asyncio
async def test_internal_refund_uncharges_unused(
    http_client, tenant_headers, payment_client
):
    from conftest import internal_settle_headers

    renter = uuid.uuid4()
    lease = await _offer_and_pay(http_client, tenant_headers, renter=renter)
    refunded = await http_client.post(
        "/api/v1/hypermesh/internal/lease-violate",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={"lease_id": lease["id"], "action": "refund", "reason": "term"},
    )
    assert refunded.status_code == 200, refunded.text
    assert refunded.json()["status"] == "refunded"
    assert payment_client.uncharges
    assert payment_client.uncharges[-1]["billing_record_id"] == uuid.UUID(
        lease["billing_record_id"]
    )


def _refuse_aiuditor_http(*_args: object, **_kwargs: object) -> None:
    raise AssertionError("AIuditor HTTP client was constructed")


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_token", ["", "   ", "\t\n "])
async def test_lease_create_blank_token_is_503_without_calling_aiuditor(
    http_client,
    tenant_headers,
    app,
    payment_client,
    monkeypatch,
    raw_token: str,
):
    leak = "super-secret-internal-token"
    monkeypatch.setenv("AIUDITOR_SERVICE_URL", f"http://aiuditor.test/{leak}")
    monkeypatch.setenv("AIUDITOR_INTERNAL_TOKEN", raw_token)
    monkeypatch.setattr(
        "hypermesh_service.contract_client.httpx.AsyncClient",
        _refuse_aiuditor_http,
    )
    app.state.contract_client = resolve_contract_client()
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_lease_body(),
    )
    assert created.status_code == 503, created.text
    body = created.json()
    assert set(body) == {"detail", "code"}
    assert body["code"] == CODE_AIUDITOR_TOKEN_UNSET
    assert body["detail"] == "aiuditor owner service is not configured"
    assert leak not in created.text
    assert "aiuditor_auth" not in created.text
    assert payment_client.calls == []
    listed = await http_client.get("/api/v1/hypermesh/leases", headers=tenant_headers)
    assert listed.json() == []


@pytest.mark.asyncio
async def test_ready_flags_a_blank_contract_token(http_client, app, monkeypatch):
    monkeypatch.setenv("AIUDITOR_SERVICE_URL", "http://aiuditor.test")
    monkeypatch.setenv("AIUDITOR_INTERNAL_TOKEN", " \t ")
    app.state.contract_client = resolve_contract_client()
    resp = await http_client.get("/api/v1/hypermesh/ready")
    assert resp.status_code == 200
    assert resp.json() == {
        "status": "ok",
        "contract_client": CODE_AIUDITOR_TOKEN_UNSET,
    }


@pytest.mark.asyncio
async def test_ready_stays_ok_when_the_token_is_set(http_client, app, monkeypatch):
    monkeypatch.setenv("AIUDITOR_CONTRACT_RAIL", "operator-payment")
    monkeypatch.setenv("AIUDITOR_SERVICE_URL", "http://aiuditor.test")
    monkeypatch.setenv("AIUDITOR_INTERNAL_TOKEN", " \n super-secret-internal-token \n ")
    app.state.contract_client = resolve_contract_client()
    resp = await http_client.get("/api/v1/hypermesh/ready")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
    assert "super-secret-internal-token" not in resp.text
