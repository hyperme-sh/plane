"""Spanopticon machine/site token verify.

Brewnix sites present ``Authorization: Bearer <spanopticon-machine-site-token>``.
``site_id`` on the token is the sole scope. Not ``hm_gw_``, not host
``device_secret``, not a renter portal API key. Hash-at-rest; revoke or
expire. No prompt bodies / packet payloads in logs.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import HTTPException, Request

from hypermesh_service.domain.models import (
    DEVICE_SECRET_HEAD,
    GATEWAY_SECRET_HEAD,
    SITE_TOKEN_HEAD,
    SiteMachinePrincipal,
    looks_like_site_machine_token,
)

SITE_TOKEN_REQUIRED = "Site machine token required"
INVALID_SITE_TOKEN = "Invalid site machine token"
TICKET_PREFIX = "hm1."


def bearer_secret(request: Request) -> str | None:
    raw = request.headers.get("Authorization")
    if not raw:
        return None
    scheme, _, token = raw.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def _wrong_identity(raw: str) -> bool:
    return raw.startswith((DEVICE_SECRET_HEAD, GATEWAY_SECRET_HEAD, TICKET_PREFIX))


def verify_site_machine_token(
    store,
    raw: str,
    *,
    now: datetime | None = None,
) -> SiteMachinePrincipal | None:
    """Return ``{site_id, token_id, tenant_id, …}`` or None. Never logs the secret."""

    secret = (raw or "").strip()
    if not secret or _wrong_identity(secret) or not looks_like_site_machine_token(secret):
        return None
    # A miss loads the row from persist. A token minted on another replica is
    # therefore found here, and a revoked or expired row is found too.
    row = store.site_token_by_secret(secret)
    if row is None or not row.secret_hash:
        return None
    refresh = getattr(store, "refresh_site_token", None)
    if refresh is not None:
        # Revocation (including the one an owner change performs) is written
        # to persist by whichever replica handled it; re-read the row so this
        # replica's cache cannot keep a revoked token alive.
        row = refresh(row.tenant_id, row.id)
        if row is None or not row.secret_hash:
            return None
    if not row.is_live(now):
        return None
    return SiteMachinePrincipal(
        site_id=row.site_id,
        token_id=row.id,
        tenant_id=row.tenant_id,
        credential_prefix=row.credential_prefix,
    )


def require_site_machine_token(
    request: Request,
    store,
    *,
    now: datetime | None = None,
) -> SiteMachinePrincipal:
    """FastAPI-facing helper for later fyber.auditor / Brewnix job doors."""

    secret = bearer_secret(request)
    if secret is None:
        raise HTTPException(status_code=401, detail=SITE_TOKEN_REQUIRED)
    principal = verify_site_machine_token(store, secret, now=now or datetime.now(UTC))
    if principal is None:
        raise HTTPException(status_code=401, detail=INVALID_SITE_TOKEN)
    raw_tenant = request.headers.get("X-Tenant-ID")
    if raw_tenant:
        try:
            hdr = uuid.UUID(str(raw_tenant))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid X-Tenant-ID") from exc
        if hdr != principal.tenant_id:
            raise HTTPException(
                status_code=403,
                detail="X-Tenant-ID must match token tenant",
            )
    return principal


def require_site_token_still_live(store, principal: SiteMachinePrincipal) -> None:
    """Re-read the token row after the request has read or written site data.

    An owner change sets the new owner and revokes the site's tokens in one
    transaction. A request that authenticated just before that commit calls
    this after its reads and writes: if the change committed first, the token
    reads as revoked here and the request gets 401. Otherwise everything the
    request did happened under the previous owner.
    """

    refresh = getattr(store, "refresh_site_token", None)
    if refresh is None:
        return
    row = refresh(principal.tenant_id, principal.token_id)
    if row is None or not row.secret_hash or not row.is_live(datetime.now(UTC)):
        raise HTTPException(status_code=401, detail=INVALID_SITE_TOKEN)


def require_token_site_id(
    principal: SiteMachinePrincipal,
    site_id: str,
) -> SiteMachinePrincipal:
    """Body ``site_id`` must equal the token site. Else reject (no existence leak)."""

    if str(site_id).strip().lower() != principal.site_id:
        raise HTTPException(status_code=401, detail=INVALID_SITE_TOKEN)
    return principal
