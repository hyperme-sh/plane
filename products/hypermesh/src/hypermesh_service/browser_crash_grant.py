"""Portal backend attestation, isolated from native machine crash grants."""
import base64
import hashlib
import hmac
import json
import os
import re
import time
from typing import Literal
from uuid import UUID

from fastapi import HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from hypermesh_service.crash_identity import IdentityRequest, identity, router


class BrowserCrashGrantRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: Literal[1]
    device_id: UUID
    request_id: UUID
    subject: UUID
    issuer: str = Field(min_length=1, max_length=512)
    session_sha256: str = Field(pattern='^[a-f0-9]{64}$')
    session_expires_at: int = Field(strict=True)
    action: Literal['consent-read', 'consent-write', 'report']
    command_sha256: str = Field(pattern='^[a-f0-9]{64}$')


def permitted_backend(tenant: str, device: str, issuer: str) -> bool:
    """Exact deployment-owned triples; no wildcard or browser authority."""
    try:
        raw = os.environ.get('PORTAL_CRASH_BACKENDS', '')
        if len(raw) > 16384:
            return False
        rows = json.loads(raw)
        if not isinstance(rows, list) or not 0 < len(rows) <= 64:
            return False
        for row in rows:
            if not isinstance(row, dict) or set(row) != {'tenant', 'device', 'issuer'}:
                return False
            if any(not isinstance(row[key], str) for key in row):
                return False
            if str(UUID(row['tenant'])) != row['tenant'] or str(UUID(row['device'])) != row['device']:
                return False
        return {'tenant': tenant, 'device': device, 'issuer': issuer} in rows
    except (ValueError, TypeError):
        return False


@router.post('/browser-grant')
async def browser_grant(body: BrowserCrashGrantRequest, request: Request, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    key = os.environ.get('PORTAL_CRASH_GRANT_KEY', '')
    if os.environ.get('PORTAL_CRASH_GRANT_ENABLED') != 'true' or not re.fullmatch('[a-f0-9]{64}', key):
        raise HTTPException(503, 'Browser crash registration unavailable')
    now = int(time.time())
    if not body.subject.int or body.session_expires_at <= now:
        raise HTTPException(403, 'Current browser session required')
    # Reuse fresh enrollment, revocation and owner checks. Only a declared Portal
    # backend may attest a different session subject; native grants stay unchanged.
    fact = await identity(IdentityRequest(version=1, device_id=body.device_id,
                                         request_id=body.request_id), request, response)
    if not permitted_backend(fact['tenant'], fact['device'], body.issuer):
        raise HTTPException(403, 'Portal backend not declared')
    claim = dict(version=1, request_id=str(body.request_id), tenant=fact['tenant'],
                 device=fact['device'], backend_subject=fact['subject'],
                 subject=str(body.subject), issuer=body.issuer,
                 session_sha256=body.session_sha256, action=body.action,
                 command_sha256=body.command_sha256,
                 audience='hypermesh-portal-crash-v1', issued_at=now,
                 expires_at=min(now + 60, body.session_expires_at))
    encoded = base64.urlsafe_b64encode(json.dumps(claim, sort_keys=True, separators=(',', ':')).encode()).rstrip(b'=')
    signature = hmac.new(bytes.fromhex(key), b'hypermesh-portal-crash-v1.' + encoded, hashlib.sha256).hexdigest()
    return {'version': 1, 'grant': 'hm_web_crash_' + encoded.decode() + '.' + signature}
