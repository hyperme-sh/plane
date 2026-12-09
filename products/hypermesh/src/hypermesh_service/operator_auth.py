"""Plane operator auth for fyber.auditor resolve, privilege_grant mint, and host-cert overrides.

Portal JWT (interactive) or purpose=service API-key exchange is enforced at the
gateway: X-Api-Key + X-Tenant-ID → api-keys-service validate → short-lived
exchange JWT (spanopticon_auth=api_key, purpose claim, tenant claim).

This service:
- rejects hm_site_
- if the bearer is a gateway API-key exchange JWT, requires purpose=service
- otherwise uses X-Tenant-ID (portal human / direct-service tests)

Forbidden on this door: chat Bearer paste, KV-stashed portal JWT as the
automation path, hm_site_, purpose=renter / purpose=ir exchange.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import HTTPException, Request

from hypermesh_service.domain.models import looks_like_site_machine_token
from hypermesh_service.site_auth import bearer_secret
from hypermesh_service.tenant import require_tenant_id

PLANE_OPERATOR_REQUIRED = "Plane operator auth required"
PLANE_OPERATOR_PURPOSE_REQUIRED = "purpose service API key required"
PLANE_OPERATOR_PURPOSE_SERVICE = "service"
OPERATOR_RESOLVE_REQUIRED = "operator:resolve required"


def _exchange_jwt_claims(token: str) -> dict[str, Any] | None:
    """Local decode of the gateway-minted API-key session JWT. Not Keycloak."""

    from controlplane_identity.security.api_key_exchange_jwt import try_decode_api_key_session_jwt

    return try_decode_api_key_session_jwt(token)


def require_plane_operator(request: Request) -> uuid.UUID:
    """Portal human JWT or purpose=service API-key exchange. Never hm_site_."""

    secret = bearer_secret(request)
    if secret is not None and looks_like_site_machine_token(secret):
        raise HTTPException(status_code=401, detail=PLANE_OPERATOR_REQUIRED)
    if secret is not None:
        claims = _exchange_jwt_claims(secret)
        if claims is not None:
            purpose = str(claims.get("purpose") or "").strip().lower()
            if purpose != PLANE_OPERATOR_PURPOSE_SERVICE:
                raise HTTPException(
                    status_code=401, detail=PLANE_OPERATOR_PURPOSE_REQUIRED
                )
    return require_tenant_id(request)


def require_resolve_actor(request: Request, *, human_only: bool = False) -> uuid.UUID:
    """Human host-cert, grant, and auditor resolve.

    purpose=service automation stays. A signed-in human must carry
    operator:resolve on the tenant-session JWT. Any other portal JWT is
    refused. This does not embed a service key.
    """

    from api.domain.operator.claims import human_may_resolve, permissions_from_claims
    from controlplane_identity.security.tenant_session_jwt import try_decode_tenant_session_jwt

    secret = bearer_secret(request)
    if secret is not None and looks_like_site_machine_token(secret):
        raise HTTPException(status_code=401, detail=PLANE_OPERATOR_REQUIRED)
    if secret is None:
        raise HTTPException(status_code=401, detail=PLANE_OPERATOR_REQUIRED)
    exchange = _exchange_jwt_claims(secret)
    if exchange is not None:
        purpose = str(exchange.get("purpose") or "").strip().lower()
        if purpose != PLANE_OPERATOR_PURPOSE_SERVICE:
            raise HTTPException(status_code=401, detail=PLANE_OPERATOR_PURPOSE_REQUIRED)
        if human_only:
            raise HTTPException(403, "A human tenant session is required")
        return require_tenant_id(request)
    session = try_decode_tenant_session_jwt(secret)
    if session is None or not human_may_resolve(permissions_from_claims(session)):
        raise HTTPException(status_code=403, detail=OPERATOR_RESOLVE_REQUIRED)
    tenant = require_tenant_id(request)
    if human_only:
        from hypermesh_service.tenant import _claims_tenant
        if not str(session.get("sub") or "").strip() or _claims_tenant(session) != tenant:
            raise HTTPException(403, "A tenant-bound human session is required")
    return tenant


def require_quota_grant_actor(request: Request) -> tuple[uuid.UUID, str]:
    """Resolve authority and the verified human subject for the grant audit."""
    from api.domain.operator.claims import human_may_resolve, permissions_from_claims
    from controlplane_api.config import settings
    from controlplane_identity.internal_token import request_has_internal_token
    from controlplane_identity.security.tenant_session_jwt import is_smoke_session, try_decode_tenant_session_jwt
    from hypermesh_service.tenant import _claims_tenant

    if request.headers.get("X-Api-Key") or request_has_internal_token(request, settings.hypermesh_internal_token):
        raise HTTPException(403, "A human tenant session is required")
    secret = bearer_secret(request)
    if not secret:
        raise HTTPException(401, "A human tenant session is required")
    if _exchange_jwt_claims(secret) is not None:
        raise HTTPException(403, "A human tenant session is required")
    session = try_decode_tenant_session_jwt(secret)
    if session is None:
        raise HTTPException(401, "A valid human tenant session is required")
    subject = session.get("sub")
    if (
        not isinstance(subject, str) or not subject.strip()
        or session.get("account_type") == "service"
        or session.get("purpose") in ("renter", "service", "host_setup")
        or is_smoke_session(session)
        or not human_may_resolve(permissions_from_claims(session))
    ):
        raise HTTPException(403, OPERATOR_RESOLVE_REQUIRED)

    headers = request.headers.getlist("X-Tenant-ID")
    try:
        tenant = uuid.UUID(headers[0]) if len(headers) == 1 else None
    except ValueError:
        tenant = None
    if tenant is None:
        raise HTTPException(422, "A single valid X-Tenant-ID is required")
    if _claims_tenant(session) != tenant:
        raise HTTPException(403, "X-Tenant-ID must match token tenant")
    request.state.tenant_id = tenant
    return tenant, subject
