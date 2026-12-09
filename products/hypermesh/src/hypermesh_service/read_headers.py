"""Cache-Control and ETag for Hypermesh HTTP responses.

Public listings (``/classes``, ``/catalog``, ``/nodes``) are cacheable by
shared caches. Authenticated and mutating responses, including ``GET
/devices`` and the renter host chooser, stay ``private, no-store``. The
chooser is still served from the in-process read-through cache; the header
keeps device ids off a shared cache.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from starlette.types import ASGIApp, Message, Receive, Scope, Send

PUBLIC_CLASSES = (
    "public, max-age=10, s-maxage=15, "
    "stale-while-revalidate=120, stale-if-error=600"
)
PUBLIC_CATALOG = (
    "public, max-age=5, s-maxage=10, "
    "stale-while-revalidate=60, stale-if-error=300"
)
PUBLIC_NODES = (
    "public, max-age=5, s-maxage=10, "
    "stale-while-revalidate=30, stale-if-error=120"
)
PRIVATE_NO_STORE = "private, no-store"

_VARY = b"x-tenant-id"


@dataclass(frozen=True)
class HeaderPolicy:
    cache_control: str
    etag: bool
    vary_tenant: bool


_PUBLIC: dict[str, HeaderPolicy] = {
    "/api/v1/hypermesh/classes": HeaderPolicy(PUBLIC_CLASSES, True, True),
    "/api/v1/hypermesh/catalog": HeaderPolicy(PUBLIC_CATALOG, True, True),
    "/api/v1/hypermesh/nodes": HeaderPolicy(PUBLIC_NODES, True, True),
}

_PRIVATE = HeaderPolicy(PRIVATE_NO_STORE, False, False)


def policy_for(method: str, path: str) -> HeaderPolicy | None:
    """Header policy for one request. ``None`` leaves the response untouched."""

    normalized = path.rstrip("/") or "/"
    if not normalized.startswith("/api/v1/hypermesh"):
        return None
    if method.upper() == "GET":
        public = _PUBLIC.get(normalized)
        if public is not None:
            return public
    return _PRIVATE


def etag_for(body: bytes) -> str:
    return f'"{hashlib.sha256(body).hexdigest()}"'


def etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    want = etag.strip().removeprefix("W/").strip().strip('"')
    for part in header.split(","):
        token = part.strip()
        if token == "*":
            return True
        token = token.removeprefix("W/").strip().strip('"')
        if token == want:
            return True
    return False


def _request_header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers") or []:
        if key.lower() == name:
            return value.decode("latin-1")
    return None


def _upsert(headers: list[tuple[bytes, bytes]], name: bytes, value: bytes) -> list[tuple[bytes, bytes]]:
    kept = [(key, item) for key, item in headers if key.lower() != name]
    kept.append((name, value))
    return kept


def _drop(headers: list[tuple[bytes, bytes]], name: bytes) -> list[tuple[bytes, bytes]]:
    return [(key, item) for key, item in headers if key.lower() != name]


class PublicReadHeaderMiddleware:
    """Stamp cache headers. Public 200s gain an ETag and answer 304."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = str(scope.get("method", "GET"))
        path = str(scope.get("path", "/"))
        policy = policy_for(method, path)
        if policy is None:
            await self.app(scope, receive, send)
            return
        if not policy.etag:
            await self._stamp_only(scope, receive, send, policy)
            return
        await self._buffer(scope, receive, send, policy)

    async def _stamp_only(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        policy: HeaderPolicy,
    ) -> None:
        async def send_stamped(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = _upsert(
                    list(message.get("headers") or []),
                    b"cache-control",
                    policy.cache_control.encode("ascii"),
                )
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_stamped)

    async def _buffer(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        policy: HeaderPolicy,
    ) -> None:
        status = 200
        headers: list[tuple[bytes, bytes]] = []
        body = bytearray()

        async def capture(message: Message) -> None:
            nonlocal status, headers
            if message["type"] == "http.response.start":
                status = int(message["status"])
                headers = list(message.get("headers") or [])
                return
            if message["type"] == "http.response.body":
                body.extend(message.get("body") or b"")
                if message.get("more_body"):
                    return
                await _send_buffered(
                    send,
                    scope,
                    status,
                    headers,
                    bytes(body),
                    policy,
                )
                return
            await send(message)

        await self.app(scope, receive, capture)


async def _send_buffered(
    send: Send,
    scope: Scope,
    status: int,
    headers: list[tuple[bytes, bytes]],
    body: bytes,
    policy: HeaderPolicy,
) -> None:
    effective = policy if status == 200 else _PRIVATE
    if effective.etag and status == 200:
        tag = etag_for(body)
        headers = _upsert(headers, b"etag", tag.encode("ascii"))
        if etag_matches(_request_header(scope, b"if-none-match"), tag):
            headers = _drop(headers, b"content-length")
            headers = _upsert(
                headers,
                b"cache-control",
                effective.cache_control.encode("ascii"),
            )
            if effective.vary_tenant:
                headers = _upsert(headers, b"vary", _VARY)
            await send({"type": "http.response.start", "status": 304, "headers": headers})
            await send({"type": "http.response.body", "body": b""})
            return
    headers = _upsert(
        headers, b"cache-control", effective.cache_control.encode("ascii")
    )
    if effective.vary_tenant:
        headers = _upsert(headers, b"vary", _VARY)
    headers = _upsert(headers, b"content-length", str(len(body)).encode("ascii"))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})
