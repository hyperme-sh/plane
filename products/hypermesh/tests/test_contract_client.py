from __future__ import annotations

import logging
import uuid
import json
from datetime import UTC, datetime, timedelta
from collections.abc import Callable

import httpx
import pytest
from fastapi import HTTPException

from hypermesh_service.aiuditor_writer import WRITER_MISMATCH, require_writer
from hypermesh_service.contract_client import (
    CODE_AIUDITOR_AUTH,
    CODE_AIUDITOR_BAD_RESPONSE,
    CODE_AIUDITOR_FULFILL_REJECTED,
    CODE_AIUDITOR_META_REJECTED,
    CODE_AIUDITOR_TOKEN_UNSET,
    CODE_AIUDITOR_UNREACHABLE,
    CODE_AIUDITOR_WRITER_MISMATCH,
    AiuditorCallError,
    FakeContractClient,
    HttpContractClient,
    TokenUnsetContractClient,
    resolve_contract_client,
)

_UNSET_LOG = "AIUDITOR_SERVICE_URL is set but AIUDITOR_INTERNAL_TOKEN is empty"
_LEAK = "super-secret-internal-token"

_LOG = "hypermesh_service.contract_client"
_TOKEN = "super-secret-internal-token"
_MARKET = {"role": "global", "writer": "market", "parent": False}


def test_require_writer_defaults_to_market():
    require_writer("market")
    with pytest.raises(HTTPException) as exc:
        require_writer("private")
    assert exc.value.status_code == 503
    assert exc.value.detail == WRITER_MISMATCH


def test_require_writer_any_skips(monkeypatch):
    monkeypatch.setenv("AIUDITOR_REQUIRED_WRITER", "any")
    require_writer("private")
    require_writer("none")


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> HttpContractClient:
    return HttpContractClient(
        "http://aiuditor.test",
        internal_token=_TOKEN,
        expected_rail="operator-payment",
        transport=httpx.MockTransport(handler),
    )


def _owner_reply(request, contract_id=None):
    payload = json.loads(request.content)
    now = datetime.now(UTC)
    return {"id": str(contract_id or uuid.uuid4()), "tenant_id": request.headers["X-Tenant-ID"],
            "lease_id": payload["lease_id"], "parties": [{"role": "renter", "subject": payload["renter_subject"]},
            {"role": "host", "subject": payload["host_subject"]}], "status": "signed", "rail": "operator-payment",
            "meters": payload["meters"], "signed_by": "checkout", "signed_at": now.isoformat(),
            "until": (now + timedelta(hours=payload["reserved_hours"])).isoformat()}


async def _fulfill(client: HttpContractClient) -> uuid.UUID:
    return await client.fulfill(
        tenant_id=uuid.uuid4(),
        lease_id=uuid.uuid4(),
        reserved_hours=1,
        renter_subject="renter",
        host_subject="host",
    )


def _assert_code(exc: pytest.ExceptionInfo[HTTPException], code: str, line: str, caplog) -> None:
    err = exc.value
    assert isinstance(err, AiuditorCallError)
    assert err.status_code == 503
    assert err.aiuditor_code == code
    assert line in caplog.text
    assert _TOKEN not in caplog.text


@pytest.mark.asyncio
async def test_http_fulfill_checks_meta_writer(caplog):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/meta"):
            return httpx.Response(
                200, json={"role": "operator", "writer": "private", "parent": False}
            )
        return httpx.Response(201, json=_owner_reply(request))

    client = _client(handler)
    with caplog.at_level(logging.WARNING, logger=_LOG):
        with pytest.raises(HTTPException) as exc:
            await _fulfill(client)
    _assert_code(
        exc,
        CODE_AIUDITOR_WRITER_MISMATCH,
        "aiuditor checkout step=meta http_status=200 code=aiuditor_writer_mismatch",
        caplog,
    )
    assert calls == ["/api/v1/aiuditor/meta"]


@pytest.mark.asyncio
async def test_http_fulfill_accepts_market_writer():
    contract_id = uuid.uuid4()
    seen_token: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_token.append(request.headers["X-Internal-Token"])
        if request.url.path.endswith("/meta"):
            return httpx.Response(200, json=_MARKET)
        return httpx.Response(201, json=_owner_reply(request, contract_id))

    got = await _fulfill(_client(handler))
    assert got == contract_id
    assert seen_token == [_TOKEN, _TOKEN]


@pytest.mark.asyncio
async def test_http_fulfill_names_meta_rejection(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "down"})

    with caplog.at_level(logging.WARNING, logger=_LOG):
        with pytest.raises(HTTPException) as exc:
            await _fulfill(_client(handler))
    _assert_code(
        exc,
        CODE_AIUDITOR_META_REJECTED,
        "aiuditor checkout step=meta http_status=503 code=aiuditor_meta_rejected",
        caplog,
    )
    assert "down" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_http_fulfill_names_meta_auth(caplog, status: int):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"detail": "internal token required to consume"})

    with caplog.at_level(logging.WARNING, logger=_LOG):
        with pytest.raises(HTTPException) as exc:
            await _fulfill(_client(handler))
    _assert_code(
        exc,
        CODE_AIUDITOR_AUTH,
        f"aiuditor checkout step=meta http_status={status} code=aiuditor_auth",
        caplog,
    )
    assert exc.value.detail == "aiuditor auth failed"
    assert "token" not in str(exc.value.detail)
    assert "internal token required" not in caplog.text


@pytest.mark.asyncio
async def test_http_fulfill_names_unreachable_meta(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    with caplog.at_level(logging.WARNING, logger=_LOG):
        with pytest.raises(HTTPException) as exc:
            await _fulfill(_client(handler))
    _assert_code(
        exc,
        CODE_AIUDITOR_UNREACHABLE,
        "aiuditor checkout step=meta http_status=none code=aiuditor_unreachable",
        caplog,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"not-json", b"[1, 2]"])
async def test_http_fulfill_names_bad_meta_body(caplog, body: bytes):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"content-type": "application/json"})

    with caplog.at_level(logging.WARNING, logger=_LOG):
        with pytest.raises(HTTPException) as exc:
            await _fulfill(_client(handler))
    _assert_code(
        exc,
        CODE_AIUDITOR_BAD_RESPONSE,
        "aiuditor checkout step=meta http_status=200 code=aiuditor_bad_response",
        caplog,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_http_fulfill_names_fulfill_auth(caplog, status: int):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/meta"):
            return httpx.Response(200, json=_MARKET)
        return httpx.Response(status, json={"detail": "internal token required to consume"})

    with caplog.at_level(logging.WARNING, logger=_LOG):
        with pytest.raises(HTTPException) as exc:
            await _fulfill(_client(handler))
    _assert_code(
        exc,
        CODE_AIUDITOR_AUTH,
        f"aiuditor checkout step=fulfill http_status={status} code=aiuditor_auth",
        caplog,
    )
    assert exc.value.detail == "aiuditor auth failed"
    assert "token" not in str(exc.value.detail)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [409, 422, 500])
async def test_http_fulfill_names_fulfill_rejection(caplog, status: int):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/meta"):
            return httpx.Response(200, json=_MARKET)
        return httpx.Response(status, json={"detail": "no"})

    with caplog.at_level(logging.WARNING, logger=_LOG):
        with pytest.raises(HTTPException) as exc:
            await _fulfill(_client(handler))
    _assert_code(
        exc,
        CODE_AIUDITOR_FULFILL_REJECTED,
        f"aiuditor checkout step=fulfill http_status={status} code=aiuditor_fulfill_rejected",
        caplog,
    )
    assert '"detail": "no"' not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(201, json={"ok": True}),
        httpx.Response(201, content=b"not-json"),
    ],
)
async def test_http_fulfill_names_bad_fulfill_body(caplog, response: httpx.Response):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/meta"):
            return httpx.Response(200, json=_MARKET)
        return response

    with caplog.at_level(logging.WARNING, logger=_LOG):
        with pytest.raises(HTTPException) as exc:
            await _fulfill(_client(handler))
    _assert_code(
        exc,
        CODE_AIUDITOR_BAD_RESPONSE,
        "aiuditor checkout step=fulfill http_status=201 code=aiuditor_bad_response",
        caplog,
    )


class _TeardownBoom(httpx.AsyncBaseTransport):
    """Requests succeed. Closing the client raises, which is the outer handler."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/meta"):
            return httpx.Response(200, json=_MARKET)
        return httpx.Response(201, json=_owner_reply(request))

    async def aclose(self) -> None:
        raise httpx.ConnectError("client teardown")


@pytest.mark.asyncio
async def test_http_fulfill_names_client_teardown(caplog):
    client = HttpContractClient(
        "http://aiuditor.test",
        internal_token=_TOKEN,
        expected_rail="operator-payment",
        transport=_TeardownBoom(),
    )
    with caplog.at_level(logging.WARNING, logger=_LOG):
        with pytest.raises(HTTPException) as exc:
            await _fulfill(client)
    _assert_code(
        exc,
        CODE_AIUDITOR_UNREACHABLE,
        "aiuditor checkout step=client http_status=none code=aiuditor_unreachable",
        caplog,
    )
    assert "step=fulfill" not in caplog.text


@pytest.mark.asyncio
async def test_http_fulfill_names_unreachable_fulfill(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/meta"):
            return httpx.Response(200, json=_MARKET)
        raise httpx.ConnectError("connection refused")

    with caplog.at_level(logging.WARNING, logger=_LOG):
        with pytest.raises(HTTPException) as exc:
            await _fulfill(_client(handler))
    _assert_code(
        exc,
        CODE_AIUDITOR_UNREACHABLE,
        "aiuditor checkout step=fulfill http_status=none code=aiuditor_unreachable",
        caplog,
    )


def _refuse_aiuditor_http(*_args: object, **_kwargs: object) -> None:
    raise AssertionError("AIuditor HTTP client was constructed")


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_token", ["", " ", "\t", "\n\t ", " \u00a0"])
async def test_blank_token_is_unset_and_skips_http(
    monkeypatch, caplog, raw_token: str
):
    monkeypatch.setenv("AIUDITOR_SERVICE_URL", f"http://aiuditor.test/{_LEAK}")
    monkeypatch.setenv("AIUDITOR_INTERNAL_TOKEN", raw_token)
    monkeypatch.setattr(
        "hypermesh_service.contract_client.httpx.AsyncClient",
        _refuse_aiuditor_http,
    )
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        client = resolve_contract_client()
        assert isinstance(client, TokenUnsetContractClient)
        with pytest.raises(HTTPException) as exc:
            await _fulfill(client)
    assert exc.value.status_code == 503
    assert isinstance(exc.value, AiuditorCallError)
    assert exc.value.aiuditor_code == CODE_AIUDITOR_TOKEN_UNSET
    assert exc.value.detail == "aiuditor owner service is not configured"
    ours = [record for record in caplog.records if record.name == _LOG]
    errors = [record for record in ours if record.levelno == logging.ERROR]
    assert len(errors) == 1
    assert errors[0].getMessage() == _UNSET_LOG
    assert errors[0].args in ((), None)
    assert "AIUDITOR_INTERNAL_TOKEN" in errors[0].getMessage()
    warnings = [record for record in ours if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].getMessage() == (
        "aiuditor checkout step=config http_status=none code=aiuditor_token_unset"
    )
    for record in ours:
        message = record.getMessage()
        assert _LEAK not in message
        assert repr(raw_token) not in message


@pytest.mark.asyncio
async def test_padded_token_still_fulfills_and_is_not_logged(monkeypatch, caplog):
    monkeypatch.setenv("AIUDITOR_CONTRACT_RAIL", "operator-payment")
    monkeypatch.setenv("AIUDITOR_SERVICE_URL", "http://aiuditor.test/")
    monkeypatch.setenv("AIUDITOR_INTERNAL_TOKEN", f"\n {_TOKEN} \n")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["X-Internal-Token"])
        if request.url.path.endswith("/meta"):
            return httpx.Response(200, json=_MARKET)
        return httpx.Response(201, json=_owner_reply(request))

    with caplog.at_level(logging.DEBUG, logger=_LOG):
        client = resolve_contract_client()
        assert isinstance(client, HttpContractClient)
        client._transport = httpx.MockTransport(handler)
        got = await _fulfill(client)
    assert isinstance(got, uuid.UUID)
    assert seen == [_TOKEN, _TOKEN]
    assert _TOKEN not in caplog.text
    assert _UNSET_LOG not in caplog.text


def test_missing_service_url_fails_closed(monkeypatch, caplog):
    monkeypatch.delenv("AIUDITOR_SERVICE_URL", raising=False)
    monkeypatch.setenv("AIUDITOR_INTERNAL_TOKEN", " ")
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        client = resolve_contract_client()
    assert isinstance(client, TokenUnsetContractClient)
    assert _UNSET_LOG not in caplog.text


def test_override_ignores_a_blank_token(monkeypatch, caplog):
    monkeypatch.setenv("AIUDITOR_SERVICE_URL", f"http://aiuditor.test/{_LEAK}")
    monkeypatch.setenv("AIUDITOR_INTERNAL_TOKEN", " ")
    sentinel = FakeContractClient()
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        assert resolve_contract_client(sentinel) is sentinel
    assert _UNSET_LOG not in caplog.text
    assert _LEAK not in caplog.text


@pytest.mark.asyncio
async def test_startup_logs_blank_token_once(monkeypatch, caplog):
    monkeypatch.setenv("FASTAPI_ENV", "production")
    monkeypatch.setenv("HYPERMESH_PRICING_ROUNDS_ENABLED", "0")
    monkeypatch.setenv("AIUDITOR_SERVICE_URL", f"http://aiuditor.test/{_LEAK}")
    monkeypatch.setenv("AIUDITOR_INTERNAL_TOKEN", " \t ")
    monkeypatch.setattr(
        "api.core.config.settings.database_url",
        "postgresql+asyncpg://x:x@localhost:1/x",
    )
    from asgi_lifespan import LifespanManager

    from hypermesh_service.app import create_app

    app = create_app(enable_db_middleware=False, test_event_sink=[])
    with caplog.at_level(logging.DEBUG, logger=_LOG):
        async with LifespanManager(app):
            assert isinstance(app.state.contract_client, TokenUnsetContractClient)
    errors = [
        record
        for record in caplog.records
        if record.levelno == logging.ERROR and record.name == _LOG
    ]
    assert len(errors) == 1
    assert errors[0].getMessage() == _UNSET_LOG
    assert errors[0].args in ((), None)
    assert _LEAK not in errors[0].getMessage()
    assert " \t " not in errors[0].getMessage()


@pytest.mark.asyncio
@pytest.mark.parametrize('field,value', [
    ('tenant_id', 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'), ('lease_id', 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'),
    ('status', 'draft'), ('rail', 'other'), ('until', '2000-01-01T00:00:00Z'),
    ('until', '2099-01-01T00:00:00'), ('parties', [{'role': 'host', 'subject': 'attacker'}]),
    ('meters', ['token_digest_count']), ('signed_by', None), ('signed_at', None),
])
async def test_owner_response_must_prove_the_requested_lease_binding(field, value):
    def handler(request):
        if request.url.path.endswith('/meta'):
            return httpx.Response(200, json=_MARKET)
        body = _owner_reply(request)
        body[field] = value
        return httpx.Response(201, json=body)
    with pytest.raises(AiuditorCallError) as failed:
        await _fulfill(_client(handler))
    assert failed.value.aiuditor_code == CODE_AIUDITOR_BAD_RESPONSE


@pytest.mark.asyncio
async def test_owner_cannot_substitute_a_named_contract():
    def handler(request):
        if request.url.path.endswith('/meta'):
            return httpx.Response(200, json=_MARKET)
        return httpx.Response(201, json=_owner_reply(request))
    with pytest.raises(AiuditorCallError):
        await _client(handler).fulfill(tenant_id=uuid.uuid4(), lease_id=uuid.uuid4(),
            reserved_hours=1, renter_subject='renter', host_subject='host', contract_id=uuid.uuid4())


@pytest.mark.asyncio
async def test_missing_owner_url_never_mints_a_local_contract(monkeypatch):
    monkeypatch.delenv('AIUDITOR_SERVICE_URL', raising=False)
    monkeypatch.setenv('AIUDITOR_INTERNAL_TOKEN', _TOKEN)
    with pytest.raises(AiuditorCallError) as failed:
        await _fulfill(resolve_contract_client())
    assert failed.value.aiuditor_code == CODE_AIUDITOR_TOKEN_UNSET


def test_missing_contract_rail_fails_closed(monkeypatch):
    monkeypatch.setenv("AIUDITOR_SERVICE_URL", "http://owner.test")
    monkeypatch.setenv("AIUDITOR_INTERNAL_TOKEN", _TOKEN)
    monkeypatch.delenv("AIUDITOR_CONTRACT_RAIL", raising=False)
    assert isinstance(resolve_contract_client(), TokenUnsetContractClient)


@pytest.mark.parametrize("rail", ["usdc", "external-provider"])
def test_paid_checkout_uses_separate_authority(monkeypatch, rail):
    from hypermesh_service.contract_client import PaidCheckoutClient, TokenUnsetContractClient
    monkeypatch.setenv("AIUDITOR_CONTRACT_RAIL", rail)
    monkeypatch.setenv("AIUDITOR_SERVICE_URL", "https://authority.example")
    monkeypatch.setenv("AIUDITOR_INTERNAL_TOKEN", "reader")
    monkeypatch.setenv("AIUDITOR_PAID_CHECKOUT_TOKEN", "")
    assert isinstance(resolve_contract_client(), TokenUnsetContractClient)
    monkeypatch.setenv("AIUDITOR_PAID_CHECKOUT_TOKEN", "x" * 32)
    client = resolve_contract_client()
    assert isinstance(client, PaidCheckoutClient)
    assert client.rail == rail


@pytest.mark.asyncio
@pytest.mark.parametrize("backend,rail", [("internal", None), ("http", None), (None, None), ("internal", "usdc")])
async def test_internal_checkout_requires_neutral_owner_contract(monkeypatch, backend, rail):
    monkeypatch.setenv("AIUDITOR_SERVICE_URL", "http://owner.test")
    monkeypatch.setenv("AIUDITOR_INTERNAL_TOKEN", _TOKEN)
    monkeypatch.setenv("AIUDITOR_CONTRACT_BACKEND", "internal")
    monkeypatch.delenv("AIUDITOR_CONTRACT_RAIL", raising=False)
    monkeypatch.delenv("AIUDITOR_PAID_CHECKOUT_TOKEN", raising=False)
    client = resolve_contract_client()

    def handler(request):
        if request.url.path.endswith("/meta"):
            return httpx.Response(200, json=_MARKET)
        assert request.url.path == "/api/v1/aiuditor/contracts/fulfill"
        return httpx.Response(201, json=dict(_owner_reply(request), accounting_backend=backend, rail=rail))

    client._transport = httpx.MockTransport(handler)
    if backend == "internal" and rail is None:
        assert await _fulfill(client)
    else:
        with pytest.raises(AiuditorCallError) as failed:
            await _fulfill(client)
        assert failed.value.aiuditor_code == CODE_AIUDITOR_BAD_RESPONSE
    monkeypatch.setenv("AIUDITOR_PAID_CHECKOUT_TOKEN", "p" * 40)
    assert isinstance(resolve_contract_client(), TokenUnsetContractClient)
