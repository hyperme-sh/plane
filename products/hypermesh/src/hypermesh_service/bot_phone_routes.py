"""Phone callers remain separate from the registered execution host."""
import hashlib
import time
from typing import Literal
from uuid import UUID
from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy import select, and_
from hypermesh_service.models import HypermeshDevice, HypermeshHostRegistration
from hypermesh_service.host_onboarding import snapshot, OnboardingCheck
from pydantic import BaseModel, ConfigDict, Field
from hypermesh_service import bot_phone as policy
from hypermesh_service.site_auth import bearer_secret

router = APIRouter()


class Grant(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: Literal[1]
    device_id: UUID
    enrollment_id: UUID
    assignment_id: UUID
    session_id: UUID
    expires_at: int
    revoke: bool = False


class Operation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: Literal[1]
    request_id: UUID
    device_id: UUID
    enrollment_id: UUID
    assignment_id: UUID
    session_id: UUID
    task_id: UUID
    operation_id: UUID
    request_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    command: Literal['begin', 'check', 'complete', 'cancel']


async def current(session, tid, body):
    from hypermesh_service import client_machines as clients
    state = await clients.load(session, tid, body.device_id)
    if state['status'] != 'bound' or state['request_id'] != str(body.enrollment_id):
        raise HTTPException(403, 'Current enrolled phone required')
    await clients.current_owner(session, state)
    return state


async def current_host(session, tid, state):
    from hypermesh_service import client_machines as clients
    binding = state.get('machine_binding')
    if not binding:
        raise HTTPException(403, 'Execution host binding required')
    row = (await session.execute(select(HypermeshDevice, HypermeshHostRegistration)
        .join(HypermeshHostRegistration, and_(
            HypermeshHostRegistration.device_id == HypermeshDevice.id,
            HypermeshHostRegistration.tenant_id == HypermeshDevice.tenant_id))
        .where(HypermeshDevice.tenant_id == tid,
               HypermeshDevice.id == UUID(binding['device_id']),
               HypermeshHostRegistration.state == 'completed')
        .with_for_update(of=(HypermeshDevice, HypermeshHostRegistration))
        .execution_options(populate_existing=True))).one_or_none()
    if row is None:
        raise HTTPException(403, 'Execution host unavailable')
    device, registration = row
    if (device.archived_at is not None or not device.enrolled
            or device.role != 'host' or device.host_type != 'model'
            or registration.owner_sub != binding['owner_sub']
            or str(registration.host_org_id) != binding['organization_id']):
        raise HTTPException(403, 'Execution host authority changed')
    if await clients.subject_banned(session, tid, devices=(device.id,)):
        raise HTTPException(403, 'Execution host is banned')
    # Share the onboarding identity consistency checks, without inventing or
    # borrowing the execution host's credential for a phone request.
    snapshot(device, registration, False, OnboardingCheck(protocol_version=1,
        request_id=registration.id, device_id=device.id, nonce='0'*64))


async def change(request, bot_id, transition, authorize):
    from hypermesh_service import bot_routes as bots
    try:
        return await bots.store.change(bots.tenant(request), str(bot_id), transition, authorize=authorize)
    except bots.policy.Refused as exc:
        raise HTTPException(409, str(exc)) from None


@router.post('/{bot_id}/phone/grant')
async def grant(bot_id: UUID, body: Grant, request: Request, response: Response):
    from hypermesh_service import client_machines as clients
    clients.private(response)
    who = await clients.owner(request)
    tid = UUID(who['tenant_id'])
    async def authorize(session, bot_state):
        state = await current(session, tid, body)
        await current_host(session, tid, bot_state)
        if any(state[k] != who[k] for k in ('owner_id', 'owner_sub')):
            raise HTTPException(403, 'Phone owner differs')
        return state
    def transition(state, client):
        updated = policy.grant(state, tenant_id=str(tid), owner_id=client['owner_id'],
            **body.model_dump(mode='json', exclude={'version'}), now=time.time())
        return updated, {'version': 1, 'revoked': body.revoke}
    return await change(request, bot_id, transition, authorize)


class OwnerPrompt(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: Literal[1]
    request_id: UUID
    device_id: UUID
    enrollment_id: UUID
    assignment_id: UUID
    session_id: UUID
    task_id: UUID
    request_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')


@router.post('/{bot_id}/phone/owner-prompt')
async def owner_prompt(bot_id: UUID, body: OwnerPrompt, request: Request, response: Response):
    from hypermesh_service import client_machines as clients
    clients.private(response)
    who = await clients.owner(request)
    tid = UUID(who['tenant_id'])
    async def authorize(session, bot_state):
        client = await current(session, tid, body)
        await current_host(session, tid, bot_state)
        if any(client[k] != who[k] for k in ('owner_id', 'owner_sub')):
            raise HTTPException(403, 'Phone owner differs')
        return client
    def transition(state, client):
        updated, fact = policy.admit_prompt(state, client=client,
            **body.model_dump(mode='json', exclude={
                'version', 'request_id', 'device_id', 'enrollment_id'}), now=time.time())
        return updated, {**fact, 'request_id': str(body.request_id)}
    return await change(request, bot_id, transition, authorize)


@router.post('/{bot_id}/phone/operation')
async def operation(bot_id: UUID, body: Operation, request: Request, response: Response):
    from hypermesh_service import client_machines as clients
    clients.private(response)
    tid = clients.tenant(request)
    secret = bearer_secret(request) or ''
    if not secret.startswith('hm_msi_') or len(secret) > 512:
        raise HTTPException(401, 'Enrolled phone credential required')
    async with clients.proof_budget(request, tid):
        async with clients.transaction(tid) as session:
            snapshot = await clients.load(session, tid, body.device_id, lock=False)
            if snapshot['status'] != 'bound' or snapshot['request_id'] != str(body.enrollment_id):
                raise HTTPException(403, 'Current enrolled phone required')
            await clients.current_owner(session, snapshot)
        # Never hold a database row lock across the credential authority call.
        result = await clients.authority(tid, 'client-introspect', {
            'device_id': str(body.device_id), 'request_id': str(body.enrollment_id),
            'digest': hashlib.sha256(secret.encode()).hexdigest(),
        }, authority_id=snapshot['authority_id'])
        if not isinstance(result, dict) or result.get('active') is not True:
            raise HTTPException(401, 'Phone credential is inactive')
        async def authorize(session, bot_state):
            latest = await current(session, tid, body)
            await current_host(session, tid, bot_state)
            if any(latest[k] != snapshot[k] for k in (
                    'owner_id', 'owner_sub', 'authority_id', 'control_plane_id')):
                raise HTTPException(403, 'Phone authority changed')
            return latest
        def transition(state, client):
            updated, fact = policy.operation(state, client=client,
                **body.model_dump(mode='json', exclude={'version','request_id','device_id','enrollment_id'}),
                now=time.time())
            return updated, {**fact, 'request_id': str(body.request_id)}
        return await change(request, bot_id, transition, authorize)
