"""Current User-owned billing context; verified caller bearer, no User SQL."""

from datetime import UTC, datetime
import os
import ssl
from urllib.parse import urlsplit
import uuid

import httpx
from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, StrictInt


class IdentityContext(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: StrictInt
    request_id: uuid.UUID
    tenant_id: uuid.UUID
    subject: str
    user_id: uuid.UUID
    observed_at: AwareDatetime


class BillingContext(IdentityContext):
    organization_id: uuid.UUID


async def _context(authorization, tenant_id, subject, operation):
    try:
        target = os.environ.get("USER_AUTHORITY_URL", "").rstrip("/")
        origin = urlsplit(target)
        if (
            origin.scheme != "https"
            or not origin.hostname
            or origin.username
            or origin.password
            or origin.path
            or origin.query
            or origin.fragment
        ):
            raise ValueError("Verified HTTPS User origin required")
        if not authorization.startswith("Bearer ") or not subject:
            raise ValueError("Verified caller required")
        nonce = uuid.uuid4()
        context = ssl.create_default_context(
            cafile=os.environ.get("USER_AUTHORITY_CA_FILE") or None
        )
        async with httpx.AsyncClient(
            timeout=8, follow_redirects=False, trust_env=False, verify=context
        ) as client:
            response = await client.post(
                target + "/api/v1/authority/" + operation + "-context",
                json={
                    "version": 1,
                    "request_id": str(nonce),
                    "tenant_id": str(tenant_id),
                },
                headers={"Authorization": authorization, "X-Tenant-ID": str(tenant_id)},
            )
            if response.status_code in (401, 403, 409):
                raise HTTPException(
                    response.status_code,
                    "Current unambiguous organization billing authority required",
                )
            response.raise_for_status()
            fact = (
                BillingContext if operation == "billing" else IdentityContext
            ).model_validate(response.json())
        if (
            fact.version != 1
            or fact.request_id != nonce
            or fact.tenant_id != tenant_id
            or fact.subject != subject
            or not -5 <= (datetime.now(UTC) - fact.observed_at).total_seconds() <= 30
        ):
            raise ValueError("Billing context binding differs")
        return fact
    except (OSError, UnicodeError, ValueError, TypeError, httpx.HTTPError):
        raise HTTPException(
            503, "Organization billing authority is unavailable"
        ) from None


async def billing_context(authorization, tenant_id, subject):
    return await _context(authorization, tenant_id, subject, "billing")


async def identity_context(authorization, tenant_id, subject):
    return await _context(authorization, tenant_id, subject, "identity")
