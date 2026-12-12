"""Current approval authority from User; interactive proof remains local."""

import os
import ssl
from urllib.parse import urlsplit
import uuid

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt
from hypermesh_service.site_auth import bearer_secret


class AuthorityReply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: StrictInt
    request_id: uuid.UUID
    action: str
    network: str | None
    tenant_id: uuid.UUID | None
    organization_id: uuid.UUID | None
    subject: str
    allowed: StrictBool


async def require_current_operator(request, tenant, subject):
    return await _require_current(request, tenant, subject)


async def require_current_network_operator(request, tenant, subject, *, network):
    if not isinstance(network, str) or not network or len(network) > 255:
        raise HTTPException(503, "Configured network authority is unavailable")
    return await _require_current(request, tenant, subject, network=network)


async def can_resolve_approval(request, tenant, subject) -> bool:
    return await _check_current(request, tenant, subject)


async def _require_current(request, tenant, subject, *, network=None):
    if not await _check_current(request, tenant, subject, network=network):
        raise HTTPException(403, "Current network or tenant approval authority required")


async def _check_current(request, tenant, subject, *, network=None) -> bool:
    action = "network.admin" if network is not None else "approval.resolve"
    target_context = {"network": network} if network is not None else {"tenant_id": str(tenant)}
    try:
        token = bearer_secret(request)
        origin = os.environ.get("USER_AUTHORITY_URL", "").rstrip("/")
        target = urlsplit(origin)
        if (
            not token
            or target.scheme != "https"
            or not target.hostname
            or target.username
            or target.password
            or target.path
            or target.query
            or target.fragment
        ):
            raise ValueError("Verified caller and owner origin required")
        nonce = uuid.uuid4()
        context = ssl.create_default_context(
            cafile=os.environ.get("USER_AUTHORITY_CA_FILE") or None
        )
        async with httpx.AsyncClient(
            timeout=8, follow_redirects=False, trust_env=False, verify=context
        ) as client:
            response = await client.post(
                origin + "/api/v1/authority/check",
                json={
                    "version": 1,
                    "request_id": str(nonce),
                    "action": action,
                    **target_context,
                },
                headers={
                    "Authorization": "Bearer " + token,
                    "X-Tenant-ID": str(tenant),
                },
            )
            if response.status_code in (401, 403):
                raise HTTPException(
                    response.status_code,
                    "Current network or tenant approval authority required",
                )
            response.raise_for_status()
            fact = AuthorityReply.model_validate(response.json())
        if (
            fact.version != 1
            or fact.request_id != nonce
            or fact.action != action
            or fact.network != network
            or fact.organization_id is not None
            or fact.tenant_id != (None if network is not None else tenant)
            or fact.subject != subject
        ):
            raise ValueError("Approval authority response binding differs")
        return fact.allowed
    except (OSError, UnicodeError, ValueError, TypeError, httpx.HTTPError):
        raise HTTPException(503, "Approval authority is unavailable") from None
