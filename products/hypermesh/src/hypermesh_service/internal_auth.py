"""P0-D D/E: internal settle credential or owner JWT. Not X-Tenant-ID alone."""

from __future__ import annotations

import uuid

from fastapi import HTTPException, Request, status

from controlplane_identity.internal_token import request_has_internal_token
from controlplane_identity.person_bind import uuid_from_sub
from controlplane_api.config import settings
from hypermesh_service.credential_guard import guard_credential
from hypermesh_service.lease_auth import (
    require_lease_create_principal,
    renter_exchange_may_access_lease,
    resolve_service_user,
    _exchange_jwt_claims,
    _tenant_session_claims,
)
from hypermesh_service.site_auth import bearer_secret

INTERNAL_SETTLE_REQUIRED = "internal token required (not a browser JWT)"
OWNER_OR_INTERNAL_REQUIRED = "internal token or owner JWT required"
OWNER_ACTOR_MISMATCH = "token sub must match lease renter"


def require_internal_settle(request: Request) -> None:
    """HTTP POST /internal/payment-succeeded is internal-token or bus-only."""

    guard_credential(settings.hypermesh_internal_token, "HYPERMESH_INTERNAL_TOKEN")
    if request_has_internal_token(request, settings.hypermesh_internal_token):
        return
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=INTERNAL_SETTLE_REQUIRED,
    )


def _actor_sub(request: Request) -> str | None:
    secret = bearer_secret(request)
    if secret is None:
        return None
    session = _tenant_session_claims(secret)
    if session is not None:
        sub = str(session.get("sub") or "").strip()
        return sub or None
    exchange = _exchange_jwt_claims(secret)
    if exchange is not None:
        sub = str(exchange.get("sub") or "").strip()
        return sub or None
    return None


def require_owner_or_internal(
    request: Request,
    *,
    renter_user_id: uuid.UUID,
) -> None:
    if request_has_internal_token(request, settings.hypermesh_internal_token):
        return
    if renter_exchange_may_access_lease(request, renter_user_id):
        return
    sub = _actor_sub(request)
    if sub is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=OWNER_OR_INTERNAL_REQUIRED,
        )
    as_uuid = uuid_from_sub(sub)
    if as_uuid == renter_user_id or sub == str(renter_user_id):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=OWNER_ACTOR_MISMATCH,
    )


def require_lease_close(
    request: Request, *, renter_user_id: uuid.UUID, offered: bool
) -> bool:
    """Return whether settlement is authorized; renters may withdraw offers only."""
    if request_has_internal_token(request, settings.hypermesh_internal_token):
        return True
    secret = bearer_secret(request)
    session = _tenant_session_claims(secret) if secret else None
    if session is not None:
        from api.domain.operator.claims import human_may_resolve, permissions_from_claims

        if human_may_resolve(permissions_from_claims(session)):
            return True
    require_owner_or_internal(request, renter_user_id=renter_user_id)
    if not offered:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Paid reservations cannot be ended early by the renter",
        )
    return False


async def lease_reader_id(request: Request, tenant_id: uuid.UUID) -> uuid.UUID | None:
    """Return the verified renter ID, or None for the internal service."""
    import os

    if request_has_internal_token(request, settings.hypermesh_internal_token):
        return None
    principal = require_lease_create_principal(request, tenant_id)
    sub = principal.sub
    if os.environ.get("USER_SCOPED_AUTHORITY_REQUIRED") == "1":
        from hypermesh_service.organization_authority import identity_context

        fact = await identity_context(principal.authorization, tenant_id, sub)
        return fact.user_id
    if principal.kind == "renter":
        # None means the org key may see every lease in the token tenant.
        return resolve_service_user(sub)
    reader = resolve_service_user(sub) if principal.kind == "service" else None
    reader = reader or uuid_from_sub(sub)
    if reader is None:
        raise HTTPException(403, OWNER_ACTOR_MISMATCH)
    return reader


async def require_current_owner_or_internal(request,*,tenant_id,renter_user_id):
    import os
    if os.environ.get('USER_SCOPED_AUTHORITY_REQUIRED')!='1':
        return require_owner_or_internal(request,renter_user_id=renter_user_id)
    if request_has_internal_token(request,settings.hypermesh_internal_token):return
    sub=_actor_sub(request)
    if sub is None:raise HTTPException(401,OWNER_OR_INTERNAL_REQUIRED)
    from hypermesh_service.organization_authority import identity_context
    fact=await identity_context('Bearer '+bearer_secret(request),tenant_id,sub)
    if fact.user_id!=renter_user_id:raise HTTPException(403,OWNER_ACTOR_MISMATCH)


async def require_current_lease_close(request,*,tenant_id,renter_user_id,offered):
    import os
    if os.environ.get('USER_SCOPED_AUTHORITY_REQUIRED')!='1':
        return require_lease_close(request,renter_user_id=renter_user_id,offered=offered)
    if request_has_internal_token(request,settings.hypermesh_internal_token):return True
    secret=bearer_secret(request);claims=_tenant_session_claims(secret) if secret else None
    if claims is not None:
        from api.domain.operator.claims import human_may_resolve,permissions_from_claims
        if human_may_resolve(permissions_from_claims(claims)):
            from hypermesh_service.lease_operator_authority import require_current_operator
            try:
                await require_current_operator(request,tenant_id,str(claims.get('sub') or ''))
                return True
            except HTTPException as refusal:
                if refusal.status_code!=403:raise
    await require_current_owner_or_internal(request,tenant_id=tenant_id,renter_user_id=renter_user_id)
    if not offered:raise HTTPException(403,'Paid reservations cannot be ended early by the renter')
    return False
