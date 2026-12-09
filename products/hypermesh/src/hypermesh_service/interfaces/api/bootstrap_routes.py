"""Anonymous, read-only access to published host installation artifacts."""
from __future__ import annotations

import asyncio
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse

from hypermesh_service.updates.source import (
    ManifestRejected, ReleaseNotFound, UpdateSourceUnavailable,
)

router = APIRouter(prefix="/hypermesh/public/host-releases", tags=["hypermesh-host-install"])


def _source(request: Request):
    runtime = getattr(request.app.state, "agent_updates", None)
    if runtime is None:
        raise HTTPException(503, "host releases unavailable", headers={"Retry-After": "60"})
    return runtime.source


@router.get("/{channel}")
async def host_release_index(channel: Literal["test", "prod"], request: Request):
    try:
        async with asyncio.timeout(15):
            metadata = await _source(request).public_index(channel)
    except ReleaseNotFound:
        return Response(status_code=204, headers={"Cache-Control": "no-store"})
    except (UpdateSourceUnavailable, ManifestRejected, TimeoutError):
        raise HTTPException(503, "host releases unavailable", headers={"Retry-After": "60"}) from None
    from fastapi.responses import JSONResponse
    return JSONResponse(metadata, headers={"Cache-Control": "public, max-age=30"})


@router.get("/{channel}/{release_id}/{name}")
async def host_release_artifact(
    channel: Literal["test", "prod"], release_id: str, name: str, request: Request,
):
    try:
        async with asyncio.timeout(15):
            url = await _source(request).public_artifact(channel, release_id, name)
    except ReleaseNotFound:
        raise HTTPException(404, "published artifact not found") from None
    except (UpdateSourceUnavailable, ManifestRejected, TimeoutError):
        raise HTTPException(503, "host artifact unavailable", headers={"Retry-After": "60"}) from None
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(503, "host artifact unavailable")
    # SAS is a short-lived GET-only capability. Never include it in diagnostic
    # text, cached channel indexes or logs; redirects must not be cached.
    return RedirectResponse(url, status_code=307, headers={
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
    })


installation_router = APIRouter(prefix="/hypermesh/public", tags=["hypermesh-host-install"])


@installation_router.get("/host-installation")
async def host_installation():
    """Public network identity; no user, credential, or enrollment authority."""
    from controlplane_api.config import settings
    from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID
    from fastapi.responses import JSONResponse

    issuer = settings.keycloak_issuer or ""
    parsed = urlsplit(issuer)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment):
        raise HTTPException(503, "host installation configuration unavailable")
    return JSONResponse(
        {"schema": 1, "tenant_id": str(MARKETPLACE_TENANT_ID), "issuer": issuer},
        headers={"Cache-Control": "no-store"},
    )
