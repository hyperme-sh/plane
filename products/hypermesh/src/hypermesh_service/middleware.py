"""Per-request DB session + RLS GUC from the bound credential, not the header alone."""

from __future__ import annotations

import asyncio
import logging
import os
import re

from fastapi import HTTPException, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from controlplane_tenancy.db_session import (
    get_session_maker,
    reset_db_session,
    set_db_session,
)
from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc

from hypermesh_service.data_credentials import BANS, authorize_data
from hypermesh_service.seed import MARKETPLACE_TENANT_ID
from hypermesh_service.tenant import rls_tenant_id
from hypermesh_service.pricing_transparency import PUBLIC_PRICING_PATH
from hypermesh_service.public_network_health import PUBLIC_NETWORK_HEALTH_PATH

logger = logging.getLogger(__name__)

_REVISION_HEADER = "x-hypermesh-revision"
_REVISION_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")


def revision_token() -> str:
    """Deployed fleet sha, or the sha baked at build time.

    Compose sets ``HYPERMESH_REVISION`` to ``SPANOPTICON_IMAGE_TAG``. A carried
    image's baked ``SOURCE_SHA`` is the commit that built it, not the fleet
    sha it was retagged onto, so the runtime value wins. An empty override
    falls back to ``HYPERMESH_SOURCE_SHA``.
    """

    for name in ("HYPERMESH_REVISION", "HYPERMESH_SOURCE_SHA"):
        raw = os.environ.get(name, "").strip()
        if raw and _REVISION_TOKEN.fullmatch(raw):
            return raw
    return ""


def stamp_revision(response: Response) -> Response:
    """Name the image that answered. Empty when the process was not built with a sha."""

    token = revision_token()
    if token:
        response.headers[_REVISION_HEADER] = token
    return response


class RevisionHeaderMiddleware:
    """Stamp ``x-hypermesh-revision`` on every response this process sends.

    ``ServerErrorMiddleware`` sits outside user middleware, so the lease
    exception handler still calls ``stamp_revision`` for that page. This
    covers every response that returns through the stack, including health.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        name = _REVISION_HEADER.encode("ascii")

        async def send_stamped(message: Message) -> None:
            if message["type"] == "http.response.start":
                token = revision_token()
                headers = list(message.get("headers") or [])
                if token and not any(key.lower() == name for key, _ in headers):
                    headers.append((name, token.encode("ascii")))
                    message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_stamped)


async def commit_request(session: object, response: Response) -> Response:
    """Commit the request GUC. A failed commit must not replace the handler body."""

    commit = getattr(session, "commit", None)
    if not callable(commit):
        return response
    try:
        await commit()
    except Exception:
        logger.exception("hypermesh request commit failed")
        rollback = getattr(session, "rollback", None)
        if callable(rollback):
            try:
                await rollback()
            except Exception:
                logger.exception("hypermesh request rollback failed")
    return stamp_revision(response)


class HypermeshServiceDbMiddleware(BaseHTTPMiddleware):
    """Sets app.current_tenant_id from the bound credential for RLS."""

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)
        self._ban_admission = asyncio.BoundedSemaphore(1)
        self._discovery_admission = asyncio.BoundedSemaphore(3)

    async def dispatch(self, request: Request, call_next):
        # Process liveness must remain available while a database checkout stalls.
        if request.method == "GET" and request.url.path in ("/api/v1/health", "/api/v1/health/"):
            return await call_next(request)
        admission = getattr(request.app.state, "db_admission", None) if "app" in request.scope else None
        # Host requests can hold every HTTP permit while waiting for User.
        # Its callback uses only the primary engine and sets its own tenant GUC.
        callback = request.method == "POST" and request.scope["path"] == "/api/v1/hypermesh/internal/user/active-ban"
        if callback:
            try:
                await asyncio.to_thread(authorize_data, request, BANS)
                request.state.tenant_id = rls_tenant_id(request)
            except HTTPException as exc:
                return stamp_revision(JSONResponse(
                    status_code=exc.status_code, content={"detail": exc.detail},
                ))
            admission = self._ban_admission
        # Discovery only calls AIuditor. Bound that traffic separately so it
        # neither waits for a database permit nor holds one across the call.
        discovery = (
            request.method == "GET"
            and request.scope["path"] == "/api/v1/hypermesh/agent/identity/configuration"
        )
        if discovery:
            try:
                request.state.tenant_id = rls_tenant_id(request)
            except HTTPException as exc:
                return stamp_revision(JSONResponse(
                    status_code=exc.status_code, content={"error": exc.detail},
                ))
            admission = self._discovery_admission
        if admission is None:
            return await self._dispatch_transaction(request, call_next)
        try:
            await asyncio.wait_for(admission.acquire(), timeout=5)
        except TimeoutError:
            return stamp_revision(JSONResponse(
                status_code=503, content={"error": (
                    "Discovery capacity busy; retry" if discovery else "Database request capacity busy; retry"
                )},
                headers={"Retry-After": "1"},
            ))
        try:
            if callback or discovery:
                return stamp_revision(await call_next(request))
            return await self._dispatch_transaction(request, call_next)
        finally:
            admission.release()

    async def _dispatch_transaction(self, request: Request, call_next):
        maker = get_session_maker()
        async with maker() as session:
            token = set_db_session(session)
            try:
                await set_current_tenant_id_guc(session, None)
                try:
                    # Fixed marketplace reads ignore caller-supplied tenant scope.
                    if (request.method.upper() == "GET"
                            and request.url.path.rstrip("/") in (PUBLIC_PRICING_PATH, PUBLIC_NETWORK_HEALTH_PATH)):
                        tid = MARKETPLACE_TENANT_ID
                    else:
                        tid = rls_tenant_id(request)
                except HTTPException as exc:
                    return stamp_revision(
                        JSONResponse(
                            status_code=exc.status_code,
                            content={"error": exc.detail},
                        )
                    )
                if tid is None:
                    path = request.url.path.rstrip("/") or "/"
                    if request.method.upper() == "GET" and path in (
                        "/api/v1/hypermesh/catalog",
                        "/api/v1/hypermesh/classes",
                    ):
                        tid = MARKETPLACE_TENANT_ID
                if tid is not None:
                    await set_current_tenant_id_guc(session, tid)
                request.state.tenant_id = tid

                response = await call_next(request)
                return await commit_request(session, response)
            except Exception:
                await session.rollback()
                raise
            finally:
                reset_db_session(token)
