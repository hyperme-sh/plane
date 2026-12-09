"""Fresh enrolled-machine scope for the private crash registration broker."""
import os
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from hypermesh_service.bot_machine_routes import registration
from hypermesh_service.machine_identity import runtime_identity
from hypermesh_service.site_auth import bearer_secret
from hypermesh_service.tenant import require_tenant_id

router = APIRouter(prefix='/hypermesh/agent/crashes', tags=['crash-registration'])


class IdentityRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: Literal[1]
    device_id: UUID
    request_id: UUID


@router.post('/identity')
async def identity(body: IdentityRequest, request: Request, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    if os.environ.get('CRASH_REGISTRATION_IDENTITY_ENABLED') != 'true':
        raise HTTPException(503, 'Crash registration unavailable')
    secret = bearer_secret(request) or ''
    if not secret.startswith('hm_msi_') or not body.device_id.int or not body.request_id.int:
        raise HTTPException(401, 'Enrolled machine identity required')
    tenant = require_tenant_id(request)
    device = await runtime_identity(request, secret, body.device_id)
    if device != body.device_id:
        raise HTTPException(403, 'Machine identity differs')
    bound = await registration(str(tenant), device)
    try:
        subject = UUID(bound['owner_sub'])
        if not subject.int:
            raise ValueError()
    except (ValueError, KeyError, TypeError):
        raise HTTPException(403, 'Canonical registered owner required') from None
    return {'version': 1, 'request_id': str(body.request_id), 'tenant': str(tenant),
            'device': str(device), 'subject': str(subject)}


class GrantRequest(IdentityRequest):
    event_id: str = Field(max_length=32)
    captured_at: str = Field(max_length=40)
    payload_sha256: str = Field(max_length=64)


@router.post('/grant')
async def grant(body: GrantRequest, request: Request, response: Response):
    import base64
    from datetime import datetime
    import hashlib
    import hmac
    import json
    import re
    import time
    key = os.environ.get('CRASH_REGISTRATION_GRANT_KEY', '')
    if not re.fullmatch('[a-f0-9]{64}', key):
        raise HTTPException(503, 'Crash registration unavailable')
    if (not re.fullmatch('[a-f0-9]{32}', body.event_id) or int(body.event_id,16)==0
            or not re.fullmatch('[a-f0-9]{64}',body.payload_sha256)
            or len(body.captured_at)>40 or not body.captured_at.endswith('Z')):
        raise HTTPException(400,'Invalid capture binding')
    now = int(time.time())
    try:
        captured = datetime.fromisoformat(body.captured_at[:-1]+'+00:00').timestamp()
        if captured > now+1 or captured <= now-86400:
            raise ValueError()
    except (ValueError, OverflowError):
        raise HTTPException(400,'Invalid capture time') from None
    fact = await identity(IdentityRequest(version=body.version,device_id=body.device_id,
                                         request_id=body.request_id),request,response)
    fact.update(audience='hypermesh-crash-registration-v1',event_id=body.event_id,
                captured_at=body.captured_at,payload_sha256=body.payload_sha256,
                issued_at=now,expires_at=now+60)
    encoded=base64.urlsafe_b64encode(json.dumps(fact,sort_keys=True,separators=(',',':')).encode()).rstrip(b'=')
    signature=hmac.new(bytes.fromhex(key),b'hypermesh-crash-registration-v1.'+encoded,hashlib.sha256).hexdigest()
    return {'version':1,'grant':'hm_crash_'+encoded.decode()+'.'+signature}
