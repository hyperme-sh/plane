"""Verified static Squad browser authority for owner operations only."""
import os
import re
import time
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text
from jwt import PyJWTError

from hypermesh_service.squad_sociacl import SEA_PUB_RE


def browser_operation(method, path):
    base = '/api/v1/hypermesh/'
    if method == 'PUT':
        return path == base + 'squad/bot-bindings'
    return method == 'POST' and (
        path in {base + 'squad/account-link/challenge', base + 'squad/account-link/submit'}
        or bool(re.fullmatch(base + r'bots/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}/forum/(tasks|control|task-status)', path)))


TEST_TENANT = UUID("afee9b29-1706-5590-bbbf-e58df8945ac0")


def _test_member_query(tenant, subject):
    """Read active membership and every applicable ban in one Plane owner snapshot."""
    if tenant != TEST_TENANT or os.getenv("HYPERMESH_DEPLOYMENT_TIER") != "test":
        raise HTTPException(403, "TEST Squad membership required")
    return text("""
        SELECT u.id FROM users u JOIN tenants t ON t.id=u.tenant_id
        WHERE t.id=:tenant AND t.is_active AND u.keycloak_sub=:subject
          AND u.is_active AND u.deleted_at IS NULL
          AND NOT EXISTS (SELECT 1 FROM account_lifecycles WHERE subject=:subject)
          AND NOT EXISTS (SELECT 1 FROM identity_retirements WHERE subject=:subject)
          AND NOT EXISTS (
              SELECT 1 FROM operator_bans b
              WHERE b.tenant_id=t.id AND b.lifted_at IS NULL AND (
                  (b.subject_kind='user' AND b.subject_id IN (u.id, :subject_id))
                  OR (b.subject_kind='group' AND EXISTS (
                      SELECT 1 FROM user_group_memberships m
                      WHERE m.tenant_id=t.id AND m.user_id=u.id AND m.group_id=b.subject_id
                  ))
              )
          )
    """), dict(tenant=tenant, subject=subject, subject_id=UUID(subject))


async def browser_owner(request, token, tenant):
    from controlplane_identity.security.keycloak_jwt import get_keycloak_jwt_validator
    from hypermesh_service.self_use import _active_member, _session

    configured = os.getenv('SQUAD_ACL_TENANT', '')
    try:
        if str(UUID(configured)) != configured or not UUID(configured).int:
            raise ValueError
    except ValueError:
        raise HTTPException(503, 'Missing or invalid SQUAD_ACL_TENANT') from None
    if tenant != configured or not browser_operation(request.method, request.url.path):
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
        if tid == TEST_TENANT and os.getenv("HYPERMESH_DEPLOYMENT_TIER") == "test":
            owner_id = (await session.execute(*_test_member_query(tid, subject))).scalar_one_or_none()
            if owner_id is None:
                raise HTTPException(403, "Active unbanned Squad membership required")
        else:
            owner_id = (await _active_member(session, tid, subject)).id
    request.state.squad_subject = subject
    request.state.squad_principal = claims['principal']
    request.state.squad_signer = claims['currentKey']
    return dict(tenant_id=tenant, owner_id=str(owner_id))
