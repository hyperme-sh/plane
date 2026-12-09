"""HTTP client for the hypermesh-pricing v0.1.1 service.

Spanopticon calls the stateless HTTP service. It does not embed the clearing
library on the happy path. Auth is ``Authorization: Bearer`` with
``PRICING_SERVICE_TOKEN``. An ``Idempotency-Key`` header is echoed by the
service and is not part of ``request_hash``.

Client budget from the v0.1.1 contract: 2 seconds per call, at most 3
attempts, jittered backoff, 90 seconds total. After that budget this client
raises ``PricingEngineError`` and does not keep retrying. The round job then
keeps the last positive price and opens an alert. It does not price locally.
"""

from __future__ import annotations

import hashlib
import json
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from hypermesh_service.pricing_config import pricing_service_token, pricing_service_url

CALL_TIMEOUT_S = 2.0
MAX_ATTEMPTS = 3
TOTAL_BUDGET_S = 90.0
BACKOFF_BASE_S = 0.25
RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504})

Sleep = Callable[[float], Awaitable[None]]
Clock = Callable[[], float]


class PricingEngineError(Exception):
    """The pricing service did not return a body inside the client budget."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        attempts: int = 0,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.attempts = attempts


def canonical_request_hash(payload: dict[str, Any]) -> str:
    """sha256 of canonical JSON. Matches ``pricing_core.hashing.request_hash``."""

    body = {key: value for key, value in payload.items() if key != "idempotency_key"}
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class PricingEngineClient:
    """One process-wide client. The transport is injectable for tests."""

    def __init__(
        self,
        base_url: str,
        *,
        token: str,
        transport: httpx.AsyncBaseTransport | None = None,
        sleeper: Sleep | None = None,
        clock: Clock | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._token = token
        self._transport = transport
        self._sleep = sleeper or asyncio_sleep
        self._clock = clock or time.monotonic
        self._rng = rng or random.Random()

    async def active_ruleset(self) -> dict[str, Any]:
        """Read the public rules card once, within a two-second total budget.

        This public GET does not send the round-service bearer or caller headers.
        Unlike round POSTs, it does not retry and amplify public read traffic.
        """
        import asyncio

        if not self._base:
            raise PricingEngineError("HYPERMESH_PRICING_URL is required", attempts=0)
        try:
            async with asyncio.timeout(CALL_TIMEOUT_S):
                async with httpx.AsyncClient(
                    timeout=CALL_TIMEOUT_S, transport=self._transport,
                    follow_redirects=False,
                ) as client:
                    response = await client.get(f"{self._base}/v1/rulesets/active")
        except (TimeoutError, httpx.TransportError) as exc:
            raise PricingEngineError("pricing rules unavailable", attempts=1) from exc
        if response.status_code != 200:
            raise PricingEngineError(
                "pricing rules unavailable", status_code=response.status_code, attempts=1,
            )
        return _object_body(response, 1)

    def deadline(self) -> float:
        return self._clock() + TOTAL_BUDGET_S

    async def post_json(
        self,
        path: str,
        body: dict[str, Any],
        *,
        idempotency_key: str,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        if not self._base or not self._token:
            raise PricingEngineError(
                "HYPERMESH_PRICING_URL and PRICING_SERVICE_TOKEN are required",
                attempts=0,
            )
        if not idempotency_key or len(idempotency_key) > 200:
            raise PricingEngineError(
                "Idempotency-Key must be 1 to 200 characters",
                attempts=0,
            )
        budget_ends = self.deadline() if deadline is None else deadline
        attempts = 0
        last_status: int | None = None
        last_message = "pricing engine did not answer"
        while attempts < MAX_ATTEMPTS:
            remaining = budget_ends - self._clock()
            if remaining <= 0:
                last_message = "pricing engine budget exhausted"
                break
            attempts += 1
            timeout_s = min(CALL_TIMEOUT_S, remaining)
            try:
                response = await self._request(path, body, idempotency_key, timeout_s)
            except httpx.TimeoutException:
                last_message = "pricing engine timed out"
                last_status = None
            except httpx.TransportError:
                last_message = "pricing engine unreachable"
                last_status = None
            else:
                if response.status_code < 400:
                    return _object_body(response, attempts)
                last_status = response.status_code
                last_message = f"pricing engine HTTP {response.status_code}"
                if response.status_code not in RETRYABLE_STATUS:
                    raise PricingEngineError(
                        last_message,
                        status_code=last_status,
                        attempts=attempts,
                    )
            if attempts >= MAX_ATTEMPTS:
                break
            remaining = budget_ends - self._clock()
            if remaining <= 0:
                last_message = "pricing engine budget exhausted"
                break
            delay = min(self._backoff(attempts), remaining)
            await self._sleep(delay)
        raise PricingEngineError(last_message, status_code=last_status, attempts=attempts)

    async def _request(
        self,
        path: str,
        body: dict[str, Any],
        idempotency_key: str,
        timeout_s: float,
    ) -> httpx.Response:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Idempotency-Key": idempotency_key,
        }
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_s),
            transport=self._transport,
        ) as client:
            return await client.post(f"{self._base}{path}", headers=headers, json=body)

    def _backoff(self, attempts: int) -> float:
        cap = BACKOFF_BASE_S * (2 ** (attempts - 1))
        return self._rng.uniform(0, cap)


def _object_body(response: httpx.Response, attempts: int) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise PricingEngineError(
            "pricing engine returned non-JSON",
            status_code=response.status_code,
            attempts=attempts,
        ) from exc
    if not isinstance(payload, dict):
        raise PricingEngineError(
            "pricing engine returned a non-object",
            status_code=response.status_code,
            attempts=attempts,
        )
    return payload


async def asyncio_sleep(delay: float) -> None:
    import asyncio

    await asyncio.sleep(delay)


def resolve_pricing_client(
    override: PricingEngineClient | None = None,
) -> PricingEngineClient:
    if override is not None:
        return override
    return PricingEngineClient(pricing_service_url(), token=pricing_service_token())
