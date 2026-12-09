"""v0.1.1 pricing client: bearer auth, 2s timeout budget, retries, typed error."""

from __future__ import annotations

import hashlib
import random

import httpx
import pytest

from hypermesh_service.pricing_client import (
    BACKOFF_BASE_S,
    CALL_TIMEOUT_S,
    MAX_ATTEMPTS,
    TOTAL_BUDGET_S,
    PricingEngineClient,
    PricingEngineError,
    canonical_request_hash,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_request_hash_matches_the_engine_canonical_json() -> None:
    payload = {"b": 1, "a": 2, "idempotency_key": "ignored"}
    expected = hashlib.sha256(b'{"a":2,"b":1}').hexdigest()
    assert canonical_request_hash(payload) == expected


def test_client_budget_constants_match_the_contract() -> None:
    assert CALL_TIMEOUT_S == 2
    assert MAX_ATTEMPTS == 3
    assert TOTAL_BUDGET_S == 90


@pytest.mark.asyncio
async def test_realtime_post_sends_bearer_and_idempotency_key() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={"engine_version": "0.1.1", "request_hash": "ab" * 32},
        )

    client = PricingEngineClient(
        "http://pricing.test",
        token="round-token",
        transport=httpx.MockTransport(handler),
    )
    body = await client.post_json(
        "/v1/rounds/realtime",
        {"round_id": "rt-1"},
        idempotency_key="c" * 64,
    )
    assert body["engine_version"] == "0.1.1"
    assert seen[0].url.path == "/v1/rounds/realtime"
    assert seen[0].headers["Authorization"] == "Bearer round-token"
    assert seen[0].headers["Idempotency-Key"] == "c" * 64


@pytest.mark.asyncio
async def test_retries_retryable_status_with_jittered_backoff() -> None:
    attempts = {"n": 0}
    sleeps: list[float] = []
    clock = _Clock()

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] < 3:
            return httpx.Response(503, json={"detail": "busy"})
        return httpx.Response(200, json={"ok": True})

    async def sleeper(delay: float) -> None:
        sleeps.append(delay)
        clock.now += delay

    client = PricingEngineClient(
        "http://pricing.test",
        token="round-token",
        transport=httpx.MockTransport(handler),
        sleeper=sleeper,
        clock=clock,
        rng=random.Random(7),
    )
    body = await client.post_json("/v1/rounds/realtime", {"round_id": "rt-1"}, idempotency_key="k")
    assert body == {"ok": True}
    assert attempts["n"] == 3
    assert len(sleeps) == 2
    assert 0 <= sleeps[0] <= BACKOFF_BASE_S
    assert 0 <= sleeps[1] <= BACKOFF_BASE_S * 2


@pytest.mark.asyncio
async def test_timeouts_raise_a_typed_error_after_three_attempts() -> None:
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        raise httpx.ReadTimeout("timed out")

    async def sleeper(delay: float) -> None:
        return None

    client = PricingEngineClient(
        "http://pricing.test",
        token="round-token",
        transport=httpx.MockTransport(handler),
        sleeper=sleeper,
        clock=_Clock(),
    )
    with pytest.raises(PricingEngineError) as exc:
        await client.post_json("/v1/floors", {"take": "0.08"}, idempotency_key="k")
    assert exc.value.attempts == 3
    assert attempts["n"] == 3
    assert "timed out" in str(exc.value)


@pytest.mark.asyncio
async def test_client_error_is_not_retried() -> None:
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        return httpx.Response(422, json={"detail": "bad round"})

    client = PricingEngineClient(
        "http://pricing.test",
        token="round-token",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(PricingEngineError) as exc:
        await client.post_json("/v1/rounds/realtime", {}, idempotency_key="k")
    assert exc.value.status_code == 422
    assert exc.value.attempts == 1
    assert attempts["n"] == 1


@pytest.mark.asyncio
async def test_budget_stops_further_attempts() -> None:
    attempts = {"n": 0}
    clock = _Clock()

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        return httpx.Response(503, json={"detail": "busy"})

    async def sleeper(delay: float) -> None:
        clock.now += TOTAL_BUDGET_S

    client = PricingEngineClient(
        "http://pricing.test",
        token="round-token",
        transport=httpx.MockTransport(handler),
        sleeper=sleeper,
        clock=clock,
    )
    with pytest.raises(PricingEngineError) as exc:
        await client.post_json("/v1/rounds/realtime", {}, idempotency_key="k")
    assert attempts["n"] == 1
    assert exc.value.attempts == 1
    assert "budget" in str(exc.value)


@pytest.mark.asyncio
async def test_missing_token_is_a_typed_error_without_a_request() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("request was sent")

    client = PricingEngineClient(
        "http://pricing.test",
        token="",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(PricingEngineError) as exc:
        await client.post_json("/v1/rounds/realtime", {}, idempotency_key="k")
    assert exc.value.attempts == 0
    assert "PRICING_SERVICE_TOKEN" in str(exc.value)
