"""Resolve current host organization through the User owner, never its SQL."""

from datetime import UTC, datetime
import uuid

import httpx
from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, StrictInt
from hypermesh_service.identity_authority import host_authority_transport


class HostScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: StrictInt
    request_id: uuid.UUID
    tenant_id: uuid.UUID
    subject: str
    user_id: uuid.UUID
    organization_id: uuid.UUID
    observed_at: AwareDatetime


async def resolve(tenant_id: uuid.UUID, subject: str):
    try:
        url, token, context = host_authority_transport()
        nonce = uuid.uuid4()
        async with httpx.AsyncClient(
            timeout=8, follow_redirects=False, trust_env=False, verify=context
        ) as client:
            response = await client.post(
                url + "/api/v1/internal/host-authority/organization",
                json={
                    "version": 1,
                    "request_id": str(nonce),
                    "tenant_id": str(tenant_id),
                    "subject": subject,
                },
                headers={
                    "Authorization": "Bearer " + token,
                    "X-Tenant-ID": str(tenant_id),
                },
            )
            if response.status_code in (403, 404):
                raise HTTPException(
                    403, "Current configured host organization required"
                )
            response.raise_for_status()
            fact = HostScope.model_validate(response.json())
        if (
            fact.version != 1
            or fact.request_id != nonce
            or fact.tenant_id != tenant_id
            or fact.subject != subject
            or not -5 <= (datetime.now(UTC) - fact.observed_at).total_seconds() <= 30
        ):
            raise ValueError("Host organization response binding differs")
        return fact
    except (KeyError, OSError, UnicodeError, ValueError, TypeError, httpx.HTTPError):
        raise HTTPException(503, "Host organization owner is unavailable") from None
