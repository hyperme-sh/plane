"""Owner-authorized phone identities; no model host, selling state or private keys."""
from __future__ import annotations

import base64
import json
import uuid
import time
from collections import deque
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from controlplane_api.config import settings
from controlplane_identity.internal_token import request_has_internal_token
from controlplane_tenancy.db_session import get_db_session, get_session_maker
from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
from hypermesh_service.bot_routes import owner as authenticated_owner
from hypermesh_service.identity_authority import load_host_member, subject_banned, tenant_is_active
from hypermesh_service.lease_auth import _tenant_session_claims
from hypermesh_service.machine_identity import Proof, authority, configured_authorities
from hypermesh_service.site_auth import bearer_secret

router = APIRouter(prefix='/hypermesh/client-machines', tags=['client-machines'])
POLICY = 'owner-attested-v1'


# Bound unauthenticated proof work before opening a transaction. The peer IP
# comes from ASGI, never an untrusted forwarded header. Deployment edge limits
# can be stricter; these process-local bounds also protect direct listeners.
_proof_hits = {}
_proof_inflight = 0

@asynccontextmanager
async def proof_budget(request, tid):
    global _proof_inflight
    now = time.monotonic()
    for key in list(_proof_hits):
        hits = _proof_hits[key]
        while hits and now - hits[0] >= 60:
            hits.popleft()
        if not hits:
            del _proof_hits[key]
    peer = request.client.host if request.client else 'unknown'
    scopes = ((('ip', peer), 60), (('tenant', str(tid)), 120))
    if (_proof_inflight >= 8 or len(_proof_hits) >= 4096
            or any(len(_proof_hits.get(key, ())) >= limit for key, limit in scopes)):
        raise HTTPException(429, 'Client proof budget exceeded; retry shortly')
    for key, _ in scopes:
        _proof_hits.setdefault(key, deque()).append(now)
    _proof_inflight += 1
    try:
        yield
    finally:
        _proof_inflight -= 1


class Enrollment(BaseModel):
    model_config = ConfigDict(extra='forbid')
    request_id: uuid.UUID
    device_id: uuid.UUID
    platform: Literal['android', 'ios']
    public_key: str = Field(min_length=44, max_length=44)
    wg_public_key: str = Field(min_length=44, max_length=44)

    @field_validator('public_key', 'wg_public_key')
    @classmethod
    def canonical_key(cls, value):
        try:
            raw = base64.b64decode(value, validate=True)
            if len(raw) != 32 or not any(raw) or base64.b64encode(raw).decode() != value:
                raise ValueError()
        except ValueError:
            raise ValueError('Canonical nonzero public key required') from None
        return value


class Lookup(BaseModel):
    model_config = ConfigDict(extra='forbid')
    device_id: uuid.UUID
    request_id: uuid.UUID
    digest: str = Field(pattern=r'^[a-f0-9]{64}$', repr=False)


def tenant(request):
    try:
        return uuid.UUID(request.headers.get('X-Tenant-ID', ''))
    except ValueError:
        raise HTTPException(400, 'Valid tenant cross-check required') from None


def private(response):
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Pragma'] = 'no-cache'


async def owner(request):
    who = await authenticated_owner(request)
    claims = _tenant_session_claims(bearer_secret(request))
    return {**who, 'owner_sub': claims['sub']}


async def current_owner(session, state):
    tid = uuid.UUID(state['tenant_id'])
    claims = {'sub': state['owner_sub']}
    if not await tenant_is_active(session, tid, claims=claims):
        raise HTTPException(403, 'Client tenant is inactive')
    member = await load_host_member(session, tid, keycloak_sub=state['owner_sub'], all_groups=True)
    if (member is None or not member.is_active or str(member.id) != state['owner_id']
            or member.keycloak_sub != state['owner_sub']):
        raise HTTPException(403, 'Original client owner is no longer authorized')
    users = [member.id]
    try:
        users.append(uuid.UUID(state['owner_sub']))
    except ValueError:
        pass
    if await subject_banned(session, tid, users=users, groups=member.group_ids,
                            devices=[uuid.UUID(state['device_id'])] if state.get('device_id') else []):
        raise HTTPException(403, 'Client authority is revoked')


def public(state):
    return {key: state[key] for key in (
        'request_id', 'device_id', 'tenant_id', 'platform', 'public_key', 'wg_public_key',
        'authority_id', 'control_plane_id', 'client_policy', 'status',
    )}


def checked(state, tid, body, *, bind=False):
    if (state['tenant_id'] != str(tid) or state['device_id'] != str(body.device_id)
            or state['request_id'] != str(body.request_id)):
        raise HTTPException(403, 'Client enrollment binding differs')
    if state['status'] == 'revoked':
        raise HTTPException(410, 'Client enrollment revoked')
    if (body.authority_id != state['authority_id']
            or body.control_plane_id != state['control_plane_id']):
        raise HTTPException(403, 'Client authority binding differs')
    if bind and (body.public_key != state['public_key'] or body.next_public_key):
        raise HTTPException(403, 'Initial client signing key differs')
    if not bind and state['status'] != 'bound':
        raise HTTPException(409, 'Bind the enrolled client signing key first')


@asynccontextmanager
async def transaction(tid):
    try:
        session = get_db_session()
    except RuntimeError:
        session = None
    try:
        if session is None:
            async with get_session_maker()() as fresh:
                async with fresh.begin():
                    await set_current_tenant_id_guc(fresh, tid)
                    yield fresh
        else:
            try:
                await set_current_tenant_id_guc(session, tid)
                yield session
                await session.commit()
                await set_current_tenant_id_guc(session, tid)
            except BaseException:
                await session.rollback()
                raise
    except IntegrityError:
        raise HTTPException(409, 'Client identity or key already enrolled') from None
    except SQLAlchemyError:
        raise HTTPException(503, 'Client enrollment storage unavailable') from None


async def load(session, tid, device, *, lock=True):
    state = (await session.execute(text('''SELECT state FROM hypermesh_client_machines
        WHERE tenant_id=:tenant AND device_id=:device''' + (' FOR UPDATE' if lock else '')),
        {'tenant': tid, 'device': device})).scalar_one_or_none()
    if state is None:
        raise HTTPException(404, 'Client enrollment unavailable')
    return dict(state)


async def save(session, tid, state):
    await session.execute(text('''UPDATE hypermesh_client_machines SET state=CAST(:state AS jsonb)
        WHERE tenant_id=:tenant AND device_id=:device'''),
        {'tenant': tid, 'device': uuid.UUID(state['device_id']), 'state': json.dumps(state)})


async def configuration(tid, selected=None):
    entries = configured_authorities()
    selected = selected or next(iter(entries))
    result = await authority(tid, 'client-configuration', {}, authority_id=selected)
    import os
    expected = {'authority_id': selected,
                'control_plane_id': os.environ.get('HYPERMESH_CONTROL_PLANE_ID', 'local'),
                'client_policy': POLICY}
    if result != expected:
        raise HTTPException(503, 'Client credential authority is not compatible')
    return expected


@router.post('')
async def enroll(request: Request, body: Enrollment, response: Response):
    private(response)
    who = await owner(request)
    tid = uuid.UUID(who['tenant_id'])
    proposed = {**body.model_dump(mode='json'), **who, 'status': 'approved'}
    async with transaction(tid) as session:
        await current_owner(session, proposed)
        config = await configuration(tid)
        proposed.update(config)
        await session.execute(text('''INSERT INTO hypermesh_client_machines
            (tenant_id,device_id,request_id,public_key,wg_public_key,state)
            VALUES (:tenant,:device,:request,:public,:wg,CAST(:state AS jsonb))
            ON CONFLICT (tenant_id,device_id) DO NOTHING'''),
            {'tenant': tid, 'device': body.device_id, 'request': body.request_id,
             'public': body.public_key, 'wg': body.wg_public_key, 'state': json.dumps(proposed)})
        state = await load(session, tid, body.device_id)
        # Lost replies retry the same durable identity; no silent overwrite or reactivation.
        fields = ('tenant_id','device_id','request_id','owner_id','owner_sub','platform','public_key','wg_public_key')
        if any(state[key] != proposed[key] for key in fields):
            raise HTTPException(409, 'Enrollment retry differs from the original request')
        if state['status'] == 'revoked':
            raise HTTPException(410, 'Client enrollment revoked; create fresh keys and identifiers')
        result = public(state)
    return result


async def exchange(request, body, response, *, bind):
    private(response)
    tid = tenant(request)
    async with proof_budget(request, tid):
        async with transaction(tid) as session:
            state = await load(session, tid, body.device_id, lock=False)
            checked(state, tid, body, bind=bind)
            await current_owner(session, state)
        # No enrollment row lock spans remote owner/credential authority calls.
        await configuration(tid, state['authority_id'])
        result = await authority(tid, 'client-bind' if bind else 'client-token',
                                 body.model_dump(mode='json'), authority_id=state['authority_id'])
        if not isinstance(result, dict) or result.get('token_type') != 'Bearer' or not isinstance(result.get('access_token'), str):
            raise HTTPException(503, 'Client credential authority returned an invalid result')
        async with transaction(tid) as session:
            state = await load(session, tid, body.device_id)
            # A concurrent local revocation must win over an in-flight exchange.
            checked(state, tid, body, bind=bind)
            state['status'] = 'bound'
            await save(session, tid, state)
    return result


@router.post('/bind')
async def bind(request: Request, body: Proof, response: Response):
    return await exchange(request, body, response, bind=True)


@router.post('/token')
async def renew(request: Request, body: Proof, response: Response):
    return await exchange(request, body, response, bind=False)


@router.post('/{device_id}/revoke')
async def revoke(request: Request, device_id: uuid.UUID, response: Response):
    private(response)
    who = await owner(request)
    tid = uuid.UUID(who['tenant_id'])
    async with transaction(tid) as session:
        state = await load(session, tid, device_id)
        if any(state[key] != who[key] for key in ('owner_id', 'owner_sub')):
            raise HTTPException(404, 'Client enrollment unavailable')
        state['status'] = 'revoked'
        await save(session, tid, state)
    # Persist refusal before contacting the authority. A failed remote call is retryable;
    # it cannot roll back Plane's denial, and direct AIuditor renewal is disallowed.
    try:
        await authority(tid, 'client-revoke', {'device_id': str(device_id), 'request_id': state['request_id']},
                        authority_id=state['authority_id'])
    finally:
        from hypermesh_service.client_mesh import retire
        await retire(state)
    return {'revoked': True}


@router.post('/introspect')
async def introspect(request: Request, body: Lookup, response: Response):
    private(response)
    if not request_has_internal_token(request, settings.hypermesh_internal_token):
        raise HTTPException(401, 'Authenticated service required')
    tid = tenant(request)
    async with transaction(tid) as session:
        state = await load(session, tid, body.device_id, lock=False)
        if state['request_id'] != str(body.request_id) or state['status'] != 'bound':
            return {'active': False}
        await current_owner(session, state)
        result = await authority(tid, 'client-introspect', body.model_dump(mode='json'),
                                 authority_id=state['authority_id'])
        if result.get('active') is not True:
            return {'active': False}
        return {'active': True, 'tenant_id': str(tid), 'device_id': str(body.device_id),
                'request_id': str(body.request_id), 'owner_id': state['owner_id'],
                'client_policy': POLICY}
