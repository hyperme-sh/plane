"""Typed lease-create failures. No bench rate and no lease price is invented."""

from __future__ import annotations

import uuid

import httpx
import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse

from hypermesh_service.domain.models import CatalogEntry, P1_NO_BOX, P2_NOTHING_CERTIFIED
from hypermesh_service.middleware import (
    RevisionHeaderMiddleware,
    commit_request,
    stamp_revision,
)
from hypermesh_service.payment_client import PaymentCheckoutError, typed_checkout_error
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from conftest import DEFAULT_RENTER_SUB, allow_p2_checkout

pytestmark = pytest.mark.catalog_gate


def _p2_body(**extra: object) -> dict[str, object]:
    body: dict[str, object] = {"request_id": str(uuid.uuid4()),
        "kind": "p2_loaded_model",
        "catalog_id": CATALOG_LLAMA_8B,
        "renter_user_id": DEFAULT_RENTER_SUB,
    }
    body.update(extra)
    return body


class _SilentPayment:
    async def read_lease_payment(self, **kwargs):
        return None

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def create_lease_payment(self, **_kwargs: object) -> None:
        self.calls.append(dict(_kwargs))
        raise AssertionError("lease payment was opened")

    async def uncharge_undelivered(self, **_kwargs: object) -> None:
        return None


class _BoomPayment(_SilentPayment):
    async def create_lease_payment(self, **_kwargs: object) -> None:
        raise RuntimeError("sk_test_should_not_leak secret token")

    async def uncharge_undelivered(self, **_kwargs: object) -> None:
        return None


class _UpstreamPayment(_SilentPayment):
    def __init__(self, *, status_code: int, code: str, error: str) -> None:
        self.status_code = status_code
        self.code = code
        self.error = error

    async def create_lease_payment(self, **_kwargs: object) -> None:
        raise PaymentCheckoutError(
            status_code=self.status_code,
            code=self.code,
            error=self.error,
        )

    async def uncharge_undelivered(self, **_kwargs: object) -> None:
        return None


async def _assert_no_lease_and_no_contract(http_client, tenant_headers, contract_client, *, pending=False) -> None:
    listed = await http_client.get("/api/v1/hypermesh/leases", headers=tenant_headers)
    assert len(listed.json()) == (1 if pending else 0)
    if pending:
        assert listed.json()[0]["status"] == "offered"
    assert contract_client.calls == []


@pytest.mark.asyncio
async def test_uncertified_catalog_is_409(http_client, tenant_headers, payment_client):
    resp = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_p2_body(),
    )
    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["code"] == "catalog_uncertified"
    assert body["detail"] == "catalog row is not certified"
    assert "error" not in body
    assert "tokens_per_sec" not in resp.text
    assert payment_client.calls == []


@pytest.mark.asyncio
async def test_null_rate_is_409(http_client, tenant_headers, app, payment_client):
    store = app.state.hm_store
    catalog = store.catalog_for(MARKETPLACE_TENANT_ID)
    row = catalog[CATALOG_LLAMA_8B]
    catalog[CATALOG_LLAMA_8B] = row.model_copy(update={"certified": True, "tokens_per_sec": None})
    resp = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_p2_body(),
    )
    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["code"] == "catalog_rate_missing"
    assert body["detail"] == "catalog rate is not certified"
    assert "tokens_per_sec" not in resp.text
    assert payment_client.calls == []


@pytest.mark.asyncio
async def test_p1_no_box_keeps_detail_and_code(http_client, tenant_headers):
    resp = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()),
            "kind": "p1_hardware",
            "class_id": "nx-volume",
            "renter_user_id": DEFAULT_RENTER_SUB,
        },
    )
    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["code"] == "no_eligible_host"
    assert body["detail"] == P1_NO_BOX


@pytest.mark.asyncio
async def test_missing_lease_price_is_422(
    http_client, tenant_headers, app, contract_client
):
    allow_p2_checkout(app.state.hm_store)
    catalog = app.state.hm_store.catalog_for(MARKETPLACE_TENANT_ID)
    catalog[CATALOG_LLAMA_8B] = catalog[CATALOG_LLAMA_8B].model_copy(
        update={"loaded_hour_min_cents": 0}
    )
    payment = _SilentPayment()
    app.state.payment_client = payment
    resp = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_p2_body(),
    )
    assert resp.status_code == 422, resp.text
    body = resp.json()
    assert body["code"] == "lease_price_missing"
    assert body["detail"] == "lease price is not set"
    assert payment.calls == []
    await _assert_no_lease_and_no_contract(http_client, tenant_headers, contract_client)


@pytest.mark.asyncio
async def test_unexpected_failure_is_class_name_only(
    http_client, tenant_headers, app, contract_client, monkeypatch
):
    allow_p2_checkout(app.state.hm_store)
    app.state.payment_client = _BoomPayment()
    resp = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_p2_body(),
    )
    assert resp.status_code == 503, resp.text
    body = resp.json()
    assert body["code"] == "lease_create_failed"
    assert body["error"] == "RuntimeError"
    assert body["detail"] == "lease create failed"
    assert "sk_test" not in resp.text
    assert "should_not_leak" not in resp.text
    await _assert_no_lease_and_no_contract(http_client, tenant_headers, contract_client, pending=True)



@pytest.mark.asyncio
async def test_payment_rejection_forwards_code_not_upstream_text(
    http_client, tenant_headers, app, contract_client, monkeypatch
):
    allow_p2_checkout(app.state.hm_store)
    app.state.payment_client = _UpstreamPayment(
        status_code=422,
        code="usdc_payment_rejected",
        error="ValidationError",
    )
    resp = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_p2_body(),
    )
    assert resp.status_code == 422, resp.text
    body = resp.json()
    assert body == {
        "detail": "lease create failed",
        "code": "usdc_payment_rejected",
        "error": "ValidationError",
    }
    await _assert_no_lease_and_no_contract(http_client, tenant_headers, contract_client, pending=True)



@pytest.mark.asyncio
async def test_payment_503_stores_no_lease_and_fulfills_nothing(
    http_client, tenant_headers, app, contract_client, monkeypatch
):
    allow_p2_checkout(app.state.hm_store)
    app.state.payment_client = _UpstreamPayment(
        status_code=503,
        code="lease_create_failed",
        error="ConnectError",
    )
    resp = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_p2_body(),
    )
    assert resp.status_code == 503, resp.text
    assert resp.json() == {
        "detail": "lease create failed",
        "code": "lease_create_failed",
        "error": "ConnectError",
    }
    await _assert_no_lease_and_no_contract(http_client, tenant_headers, contract_client, pending=True)



def test_typed_checkout_error_drops_upstream_body():
    err = typed_checkout_error(
        422,
        {
            "detail": "amount_cents: value_secret",
            "code": "usdc_payment_rejected",
            "error": "ValidationError",
            "message": "sk_test_should_not_leak",
        },
    )
    assert err.status_code == 422
    assert err.code == "usdc_payment_rejected"
    assert err.error == "ValidationError"
    assert "value_secret" not in str(err)
    assert "sk_test" not in str(err)


@pytest.mark.asyncio
async def test_precheck_failure_stays_typed(
    http_client, tenant_headers, contract_client, monkeypatch
):
    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("sk_test_should_not_leak")

    monkeypatch.setattr(
        "hypermesh_service.interfaces.api.routes._refuse_banned_device",
        _boom,
    )
    resp = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_p2_body(device_id=str(uuid.uuid4())),
    )
    assert resp.status_code == 503, resp.text
    assert resp.headers["content-type"].startswith("application/json")
    assert resp.json() == {
        "detail": "lease create failed",
        "code": "lease_create_failed",
        "error": "RuntimeError",
    }
    assert "sk_test" not in resp.text
    assert "Internal Server Error" not in resp.text
    await _assert_no_lease_and_no_contract(http_client, tenant_headers, contract_client)


@pytest.mark.asyncio
async def test_request_commit_failure_keeps_the_handler_body() -> None:
    class _Session:
        def __init__(self) -> None:
            self.rolled = False

        async def commit(self) -> None:
            raise RuntimeError("commit failed sk_test_should_not_leak")

        async def rollback(self) -> None:
            self.rolled = True

    session = _Session()
    response = JSONResponse(
        status_code=422,
        content={"detail": "provider price is not configured", "code": "provider_price_missing"},
    )
    kept = await commit_request(session, response)
    assert kept is response
    assert kept.status_code == 422
    assert b"provider_price_missing" in kept.body
    assert b"Internal Server Error" not in kept.body
    assert session.rolled is True


def test_revision_token_prefers_the_fleet_tag_over_the_baked_sha(monkeypatch) -> None:
    from hypermesh_service.middleware import revision_token

    fleet = "28988c24e3e70cd00a958e417669ed87a8d603ef"
    baked = "8c59f442032d234f30460e76b4915ba9552089a1"
    monkeypatch.setenv("HYPERMESH_REVISION", fleet)
    monkeypatch.setenv("HYPERMESH_SOURCE_SHA", baked)
    assert revision_token() == fleet
    monkeypatch.setenv("HYPERMESH_REVISION", "")
    assert revision_token() == baked
    monkeypatch.setenv("HYPERMESH_REVISION", "not a sha")
    assert revision_token() == baked


@pytest.mark.asyncio
async def test_ready_is_public_and_stamped(http_client, monkeypatch) -> None:
    sha = "28988c24e3e70cd00a958e417669ed87a8d603ef"
    monkeypatch.setenv("HYPERMESH_REVISION", sha)
    resp = await http_client.get("/api/v1/hypermesh/ready")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
    assert resp.headers["x-hypermesh-revision"] == sha


@pytest.mark.asyncio
async def test_revision_middleware_stamps_health(app, http_client, monkeypatch) -> None:
    sha = "28988c24e3e70cd00a958e417669ed87a8d603ef"
    monkeypatch.setenv("HYPERMESH_REVISION", sha)
    resp = await http_client.get("/api/v1/health/")
    assert resp.status_code == 200
    assert resp.headers["x-hypermesh-revision"] == sha
    assert any(layer.cls is RevisionHeaderMiddleware for layer in app.user_middleware)


@pytest.mark.asyncio
async def test_revision_header_names_the_image(monkeypatch) -> None:
    sha = "28988c24e3e70cd00a958e417669ed87a8d603ef"
    monkeypatch.setenv("HYPERMESH_REVISION", sha)

    class _Session:
        async def commit(self) -> None:
            return None

    response = JSONResponse(status_code=201, content={"id": "lease"})
    kept = await commit_request(_Session(), response)
    assert kept.headers["x-hypermesh-revision"] == sha
    monkeypatch.setenv("HYPERMESH_REVISION", "not a sha")
    other = stamp_revision(JSONResponse(status_code=201, content={"id": "lease"}))
    assert "x-hypermesh-revision" not in other.headers


@pytest.mark.asyncio
async def test_exception_outside_the_route_is_typed_json(
    app, http_client, tenant_headers, monkeypatch
) -> None:
    sha = "28988c24e3e70cd00a958e417669ed87a8d603ef"
    monkeypatch.setenv("HYPERMESH_REVISION", sha)

    async def boom(scope, receive, send):
        raise RuntimeError("sk_test_should_not_leak")

    # Raise at the ASGI router boundary, outside the lease route handler.
    monkeypatch.setattr(app.router, "middleware_stack", boom)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/hypermesh/leases",
            headers=tenant_headers,
            json=_p2_body(),
        )
    assert resp.status_code == 503, resp.text
    assert resp.headers["content-type"].startswith("application/json")
    assert resp.headers["x-hypermesh-revision"] == sha
    assert resp.json()["code"] == "lease_create_failed"
    assert resp.json()["error"] == "RuntimeError"
    assert "Internal Server Error" not in resp.text
    assert "sk_test" not in resp.text


def _request(method: str, path: str) -> Request:
    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 123),
            "server": ("test", 80),
        }
    )


@pytest.mark.asyncio
async def test_uncaught_lease_exception_is_typed(app) -> None:
    handler = app.exception_handlers[Exception]
    response = await handler(
        _request("POST", "/api/v1/hypermesh/leases"),
        RuntimeError("sk_test_should_not_leak"),
    )
    assert response.status_code == 503
    assert response.body == (
        b'{"detail":"lease create failed","code":"lease_create_failed","error":"RuntimeError"}'
    )
    assert b"sk_test" not in response.body
    other = await handler(
        _request("GET", "/api/v1/hypermesh/catalog"),
        RuntimeError("sk_test_should_not_leak"),
    )
    assert other.status_code == 500
    assert other.body == b"Internal Server Error"


def test_untyped_upstream_keeps_class_name_only():
    err = typed_checkout_error(500, None)
    assert err.status_code == 503
    assert err.code == "lease_create_failed"
    assert err.error == "HTTPStatusError"
    leaked = typed_checkout_error(
        502,
        {"code": "No such price", "error": "boom sk_test"},
    )
    assert leaked.code == "lease_create_failed"
    assert leaked.error == "HTTPStatusError"
    assert "sk_test" not in str(leaked)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code,word",
    [
        ("charge_total_too_low", "minimum"),
        ("charge_total_too_high", "maximum"),
    ],
)
async def test_charge_refusal_is_actionable_without_upstream_text(
    http_client, tenant_headers, app, contract_client, code, word
):
    allow_p2_checkout(app.state.hm_store)
    app.state.payment_client = _UpstreamPayment(
        status_code=422,
        code=code,
        error="ChargeRangeError",
    )
    response = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_p2_body(),
    )
    assert response.status_code == 422
    assert response.json()["code"] == code
    assert word in response.json()["detail"]
    assert "$0.50–$10,000.00 USD" in response.json()["detail"]
    assert "sk_test" not in response.text
    await _assert_no_lease_and_no_contract(http_client, tenant_headers, contract_client, pending=True)
