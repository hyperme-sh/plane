"""Tenant binding from a verified credential.

X-Tenant-ID is a cross-check, not the grant. Bound JWTs (tenant-session or
API-key exchange) carry the tenant. Internal tokens and host/door/site
machine secrets still send the header; those credentials are verified on
their own doors.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import HTTPException, Request

from controlplane_identity.internal_token import request_has_internal_token
from controlplane_api.config import settings
from hypermesh_service.domain.models import (
    DEVICE_SECRET_HEAD,
    GATEWAY_SECRET_HEAD,
    SITE_TOKEN_HEAD,
)
from hypermesh_service.seed import MARKETPLACE_TENANT_ID
from hypermesh_service.site_auth import bearer_secret

TENANT_CLAIM = "https://spanopticon.dev/tenant_id"
TICKET_PREFIX = "hm1."
HEADER_REQUIRED = "X-Tenant-ID header is required"
INVALID_HEADER = "Invalid X-Tenant-ID"
TENANT_MISMATCH = "X-Tenant-ID must match token tenant"
TOKEN_TENANT_REQUIRED = "token tenant required"
BOUND_JWT_REQUIRED = "tenant-session JWT or purpose=service exchange JWT required"


def _header_tenant(request: Request) -> uuid.UUID | None:
    raw = request.headers.get("X-Tenant-ID")
    if not raw:
        return None
    try:
        return uuid.UUID(str(raw))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=INVALID_HEADER) from exc


def _machine_bearer(secret: str) -> bool:
    return secret.startswith(
        (DEVICE_SECRET_HEAD, GATEWAY_SECRET_HEAD, SITE_TOKEN_HEAD, TICKET_PREFIX, "hm_msi_")
    )


def _claims_tenant(claims: dict[str, Any]) -> uuid.UUID | None:
    raw = claims.get(TENANT_CLAIM) or claims.get("tenant_id")
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return uuid.UUID(str(raw))
    except (ValueError, AttributeError, TypeError):
        return None


def _bound_jwt_claims(secret: str) -> dict[str, Any] | None:
    from controlplane_identity.security.api_key_exchange_jwt import (
        try_decode_api_key_session_jwt,
    )
    from controlplane_identity.security.tenant_session_jwt import try_decode_tenant_session_jwt

    session = try_decode_tenant_session_jwt(secret)
    if session is not None:
        return session
    return try_decode_api_key_session_jwt(secret)


def _tenant_from_bound_jwt(secret: str) -> uuid.UUID | None:
    """Return the tenant claim from a bound JWT, or None if this is not one.

    A bound JWT with no tenant claim is refused. A raw Keycloak (or other)
    bearer is not a bound JWT — callers must not fall back to the header.
    """

    claims = _bound_jwt_claims(secret)
    if claims is None:
        return None
    claimed = _claims_tenant(claims)
    if claimed is None:
        raise HTTPException(status_code=403, detail=TOKEN_TENANT_REQUIRED)
    return claimed


def require_tenant_id(request: Request) -> uuid.UUID:
    header = _header_tenant(request)

    if request_has_internal_token(request, settings.hypermesh_internal_token):
        if header is None:
            raise HTTPException(status_code=400, detail=HEADER_REQUIRED)
        request.state.tenant_id = header
        return header

    secret = bearer_secret(request)
    if secret is not None and _machine_bearer(secret):
        if header is None:
            raise HTTPException(status_code=400, detail=HEADER_REQUIRED)
        request.state.tenant_id = header
        return header

    if secret is not None:
        claimed = _tenant_from_bound_jwt(secret)
        if claimed is not None:
            if header is not None and header != claimed:
                raise HTTPException(status_code=403, detail=TENANT_MISMATCH)
            request.state.tenant_id = claimed
            return claimed
        raise HTTPException(status_code=401, detail=BOUND_JWT_REQUIRED)

    if header is not None:
        raise HTTPException(status_code=401, detail=BOUND_JWT_REQUIRED)
    raise HTTPException(status_code=400, detail=HEADER_REQUIRED)


def require_enroll_tenant(request: Request) -> uuid.UUID:
    """Agent enroll: the one-time enroll token is the credential.

    Header names the tenant the token was minted in. A Bearer, if present,
    must still be a bound JWT or machine secret — do not let a raw JWT
    pick the tenant.
    """

    if bearer_secret(request):
        return require_tenant_id(request)
    header = _header_tenant(request)
    if header is None:
        raise HTTPException(status_code=400, detail=HEADER_REQUIRED)
    request.state.tenant_id = header
    return header


def browse_tenant_id(request: Request) -> uuid.UUID:
    """Marketplace tenant when the marketing site omits X-Tenant-ID."""

    if not request.headers.get("X-Tenant-ID"):
        return MARKETPLACE_TENANT_ID
    raw = request.headers.get("X-Tenant-ID")
    try:
        return uuid.UUID(str(raw))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=INVALID_HEADER) from exc


def _looks_like_jwt(secret: str) -> bool:
    if _machine_bearer(secret):
        return False
    parts = secret.split(".")
    return len(parts) == 3 and all(parts)


def rls_tenant_id(request: Request) -> uuid.UUID | None:
    """Tenant for the request GUC. Bound JWT wins. Header is not a grant."""

    secret = bearer_secret(request)
    if secret is not None and not _machine_bearer(secret):
        claims = _bound_jwt_claims(secret)
        if claims is not None:
            claimed = _claims_tenant(claims)
            if claimed is None:
                raise HTTPException(status_code=403, detail=TOKEN_TENANT_REQUIRED)
            header = _header_tenant(request)
            if header is not None and header != claimed:
                raise HTTPException(status_code=403, detail=TENANT_MISMATCH)
            return claimed
        if _looks_like_jwt(secret):
            return None
    return _header_tenant(request)
