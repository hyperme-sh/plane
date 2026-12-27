"""Lease auth for the renter / portal money path.

Human portal: tenant-session JWT after OIDC + PKCE + switch-tenant.
Renter CLI and org scripts: gateway exchange JWT from a purpose=renter
API key (X-Api-Key + X-Tenant-ID at the gateway). The exchange sub is
``apikey:{key id}``; the lease user is a recorded binding when one
exists, otherwise the body's ``renter_user_id``. The token tenant is
the scope.
Server-side automation: gateway exchange JWT from a purpose=service key.

Rejects raw Keycloak, pasted API keys, ``hm_dev_`` / ``hm_rtr_`` /
``hm_site_`` / ``hm_gw_`` identities, and exchange JWTs that are not
purpose=renter or purpose=service. Signature and tenant claims are
verified.
"""

from __future__ import annotations

import uuid
from typing import Any

from dataclasses import dataclass

from fastapi import HTTPException, Request

from controlplane_identity.person_bind import can_checkout_from_claims, uuid_from_sub
from controlplane_identity.security.api_key_exchange_jwt import (
    ISSUER as API_KEY_EXCHANGE_ISSUER,
)
from hypermesh_service.domain.models import looks_like_site_machine_token
from hypermesh_service.service_user_map import resolve_service_user
from hypermesh_service.site_auth import bearer_secret

LEASE_CREATE_AUTH_REQUIRED = (
    "tenant-session JWT or purpose=service exchange JWT required"
)
LEASE_CREATE_PURPOSE_REQUIRED = "purpose renter or service API key required"
LEASE_CREATE_TENANT_MISMATCH = "token tenant must match X-Tenant-ID"
LEASE_CREATE_PURPOSE_SERVICE = "service"
LEASE_CREATE_PURPOSE_RENTER = "renter"
LEASE_CREATE_PURPOSES = frozenset(
    {LEASE_CREATE_PURPOSE_SERVICE, LEASE_CREATE_PURPOSE_RENTER}
)
LEASE_CREATE_CAN_CHECKOUT_REQUIRED = "can_checkout required"
LEASE_CREATE_RENTER_MISMATCH = "renter_user_id must match token sub"
LEASE_CREATE_SUB_UNBOUND = "token sub must bind a user"
LEASE_CREATE_SERVICE_UNBOUND = "service key has no recorded user binding"
LEASE_CREATE_RENTER_UNBOUND = "renter_user_id required for a renter API key"

TENANT_CLAIM = "https://spanopticon.dev/tenant_id"
DEVICE_SECRET_HEAD = "hm_dev_"
ROUTER_SECRET_HEAD = "hm_rtr_"
GATEWAY_SECRET_HEAD = "hm_gw_"
TICKET_PREFIX = "hm1."


def _exchange_jwt_claims(token: str) -> dict[str, Any] | None:
    from controlplane_identity.security.api_key_exchange_jwt import try_decode_api_key_session_jwt

    return try_decode_api_key_session_jwt(token)


def _tenant_session_claims(token: str) -> dict[str, Any] | None:
    from controlplane_identity.security.tenant_session_jwt import try_decode_tenant_session_jwt

    return try_decode_tenant_session_jwt(token)


def _claimed_tenant(claims: dict[str, Any]) -> str | None:
    raw = claims.get(TENANT_CLAIM) or claims.get("tenant_id")
    if raw is None or str(raw).strip() == "":
        return None
    return str(raw)


def _looks_like_forbidden_machine(token: str) -> bool:
    """Host, router, site, and gateway secrets are not a renter identity."""

    return looks_like_site_machine_token(token) or token.startswith(
        (
            DEVICE_SECRET_HEAD,
            ROUTER_SECRET_HEAD,
            GATEWAY_SECRET_HEAD,
            TICKET_PREFIX,
            "hm_msi_",
        )
    )


def refuse_machine_renter_identity(request: Request) -> None:
    """Reject hm_dev_ / hm_rtr_ / hm_site_ / hm_gw_ before tenant fallback."""

    secret = bearer_secret(request)
    if secret is not None and _looks_like_forbidden_machine(secret):
        raise HTTPException(status_code=401, detail=LEASE_CREATE_AUTH_REQUIRED)


@dataclass(frozen=True, slots=True)
class LeaseCreatePrincipal:
    authorization: str
    kind: str
    sub: str
    can_checkout: bool


def require_lease_create_authorization(
    request: Request, tenant_id: uuid.UUID
) -> str:
    """Return the verified Authorization header value. Never forward raw KC."""

    return require_lease_create_principal(request, tenant_id).authorization


def require_lease_create_principal(
    request: Request, tenant_id: uuid.UUID
) -> LeaseCreatePrincipal:
    """Verified lease-create caller plus person bind inputs."""

    secret = bearer_secret(request)
    if secret is None:
        raise HTTPException(status_code=401, detail=LEASE_CREATE_AUTH_REQUIRED)
    if _looks_like_forbidden_machine(secret):
        raise HTTPException(status_code=401, detail=LEASE_CREATE_AUTH_REQUIRED)

    session = _tenant_session_claims(secret)
    if session is not None:
        claimed = _claimed_tenant(session)
        if claimed is None or claimed != str(tenant_id):
            raise HTTPException(status_code=403, detail=LEASE_CREATE_TENANT_MISMATCH)
        return LeaseCreatePrincipal(
            authorization=f"Bearer {secret}",
            kind="tenant_session",
            sub=str(session.get("sub") or ""),
            can_checkout=can_checkout_from_claims(session),
        )

    exchange = _exchange_jwt_claims(secret)
    if exchange is not None:
        purpose = str(exchange.get("purpose") or "").strip().lower()
        # Renter checkout uses the current API-key exchange minted by the
        # edge. A retired issuer stays purpose=service.
        issuer = str(exchange.get("iss") or "")
        if purpose not in LEASE_CREATE_PURPOSES or (
            purpose == LEASE_CREATE_PURPOSE_RENTER and issuer != API_KEY_EXCHANGE_ISSUER
        ):
            raise HTTPException(
                status_code=401, detail=LEASE_CREATE_PURPOSE_REQUIRED
            )
        claimed = _claimed_tenant(exchange)
        if claimed is None or claimed != str(tenant_id):
            raise HTTPException(status_code=403, detail=LEASE_CREATE_TENANT_MISMATCH)
        return LeaseCreatePrincipal(
            authorization=f"Bearer {secret}",
            kind="renter" if purpose == LEASE_CREATE_PURPOSE_RENTER else "service",
            sub=str(exchange.get("sub") or ""),
            can_checkout=True,
        )

    raise HTTPException(status_code=401, detail=LEASE_CREATE_AUTH_REQUIRED)


def resolve_renter_user_id(
    principal: LeaseCreatePrincipal,
    body_renter: uuid.UUID | None,
) -> uuid.UUID:
    """Token sub (human), recorded key binding, or renter-key body user.

    A purpose=service key never trusts the body. A purpose=renter key's
    exchange sub is ``apikey:{id}``, not a person. A recorded binding
    wins; otherwise the body's ``renter_user_id`` names the person inside
    the token tenant. The tenant claim, not that UUID, is the scope.
    """

    if principal.kind == "tenant_session":
        if not principal.can_checkout:
            raise HTTPException(
                status_code=403, detail=LEASE_CREATE_CAN_CHECKOUT_REQUIRED
            )
        bound = uuid_from_sub(principal.sub)
        if bound is None:
            raise HTTPException(status_code=400, detail=LEASE_CREATE_SUB_UNBOUND)
        if body_renter is not None and body_renter != bound:
            raise HTTPException(status_code=403, detail=LEASE_CREATE_RENTER_MISMATCH)
        return bound

    mapped = resolve_service_user(principal.sub)
    if principal.kind == "service" and mapped is None:
        mapped = uuid_from_sub(principal.sub)
    if mapped is not None:
        if body_renter is not None and body_renter != mapped:
            raise HTTPException(status_code=403, detail=LEASE_CREATE_RENTER_MISMATCH)
        return mapped
    if principal.kind == "renter":
        if body_renter is None:
            raise HTTPException(status_code=400, detail=LEASE_CREATE_RENTER_UNBOUND)
        return body_renter
    raise HTTPException(status_code=400, detail=LEASE_CREATE_SERVICE_UNBOUND)


def renter_exchange_may_access_lease(
    request: Request, renter_user_id: uuid.UUID
) -> bool:
    """Purpose=renter exchange may act on a lease already loaded in its tenant.

    An unbound org key covers the token tenant. A recorded user binding
    cannot read or complete another person's lease.
    """

    secret = bearer_secret(request)
    if secret is None:
        return False
    exchange = _exchange_jwt_claims(secret)
    if exchange is None:
        return False
    purpose = str(exchange.get("purpose") or "").strip().lower()
    if purpose != LEASE_CREATE_PURPOSE_RENTER:
        return False
    if str(exchange.get("iss") or "") != API_KEY_EXCHANGE_ISSUER:
        return False
    bound = resolve_service_user(str(exchange.get("sub") or ""))
    return bound is None or bound == renter_user_id


async def current_billing_principal(request,tenant_id,body_renter=None):
    """Current User grants supersede cached portal groups in scoped mode."""
    import os
    from hypermesh_service.startup_lease import TENANT as startup_tenant
    if os.getenv("HYPERMESH_DEPLOYMENT_TIER") == "test" and tenant_id == startup_tenant:
        raise HTTPException(403, LEASE_CREATE_CAN_CHECKOUT_REQUIRED)
    principal=require_lease_create_principal(request,tenant_id)
    if os.environ.get('USER_SCOPED_AUTHORITY_REQUIRED')=='1':
        from hypermesh_service.organization_authority import billing_context
        fact=await billing_context(principal.authorization,tenant_id,principal.sub)
        if body_renter is not None and body_renter!=fact.user_id:
            raise HTTPException(403,LEASE_CREATE_RENTER_MISMATCH)
        request.state.billing_organization_id=fact.organization_id
        return principal,fact.user_id
    return principal,resolve_renter_user_id(principal,body_renter)
