"""Verified static Squad browser authority for owner operations only."""
import os
import re
import time
from uuid import UUID

from fastapi import HTTPException
from jwt import PyJWTError

from hypermesh_service.squad_sociacl import SEA_PUB_RE


def browser_operation(method, path):
    base = '/api/v1/hypermesh/'
    if method == 'PUT':
        return path == base + 'squad/bot-bindings'
    return method == 'POST' and (
        path in {base + 'squad/account-link/challenge', base + 'squad/account-link/submit'}
        or bool(re.fullmatch(base + r'bots/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}/forum/(tasks|control|task-status)', path)))


async def browser_owner(request, token, tenant):
    from controlplane_identity.security.keycloak_jwt import get_keycloak_jwt_validator
    from hypermesh_service.self_use import _active_member, _session

    if tenant != os.getenv('SQUAD_ACL_TENANT') or not browser_operation(request.method, request.url.path):
        raise HTTPException(401, 'Bound owner session required')
    try:
        claims = await get_keycloak_jwt_validator().validate(token)
        subject = str(UUID(claims['sub']))
    except (PyJWTError, KeyError, TypeError, ValueError, AttributeError):
        raise HTTPException(401, 'Invalid Squad browser session') from None
    audience = claims.get('aud')
    if isinstance(audience, str):
        audience = [audience]
    if (claims.get('azp') != 's3rch-web' or claims.get('typ') != 'Bearer' or 'purpose' in claims
            or not isinstance(audience, list) or 's3rch-web' not in audience
            or claims['sub'] != subject or type(claims.get('exp')) is not int or claims['exp'] <= time.time()
            or not isinstance(claims.get('scope'), str) or 'openid' not in claims['scope'].split()
            or any(claims.get(key, tenant) != tenant for key in ('tenant_id', 'https://spanopticon.dev/tenant_id'))
            or not all(isinstance(claims.get(k), str) and SEA_PUB_RE.fullmatch(claims[k])
                       for k in ('principal', 'currentKey'))):
        raise HTTPException(403, 'Squad browser authority refused')
    tid = UUID(tenant)
    async with _session(tid) as session:
        member = await _active_member(session, tid, subject)
    request.state.squad_subject = subject
    request.state.squad_principal = claims['principal']
    request.state.squad_signer = claims['currentKey']
    return dict(tenant_id=tenant, owner_id=str(member.id))
