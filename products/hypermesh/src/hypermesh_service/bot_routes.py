"""Owner-assigned bots use outbound polling, never public local control sockets."""
import secrets
import time
from typing import Literal
from uuid import UUID, uuid4
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from hypermesh_service import bot_assignment as policy
from hypermesh_service.bot_store import BotStore
from hypermesh_service.lease_auth import _tenant_session_claims, _claimed_tenant
from hypermesh_service.organization_authority import identity_context
from hypermesh_service.site_auth import bearer_secret

router = APIRouter(prefix='/hypermesh/bots', tags=['bots'])
store = BotStore()


class Body(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Enrollment(Body):
    mode: Literal['interactive', 'container']
    platform: Literal['linux', 'macos', 'windows']
    capabilities: list[str] = Field(min_length=1, max_length=32)


class Recreation(Body):
    operation_id: UUID
    action: Literal['clone', 'restore']
    session_id: UUID


class Assignment(Body):
    assignment_id: UUID
    session_id: UUID
    expires_at: int


class Control(Body):
    action: Literal['pause', 'stop', 'resume', 'revoke']


class Task(Body):
    task_id: UUID
    assignment_id: UUID
    session_id: UUID
    capability: str = Field(max_length=64)
    payload: dict


class Heartbeat(Body):
    connection_id: UUID
    local_consent: StrictBool


class Claim(Body):
    connection_id: UUID
    forum_prompt: StrictBool = False


class Completion(Body):
    connection_id: UUID
    task_id: UUID
    status: Literal['completed', 'failed', 'cancelled']


def tenant(request):
    try:
        return str(UUID(request.headers.get('X-Tenant-ID', '')))
    except ValueError:
        raise HTTPException(400, 'Valid X-Tenant-ID required') from None


async def owner(request):
    secret = bearer_secret(request)
    claims = _tenant_session_claims(secret) if secret else None
    tid = tenant(request)
    if secret and claims is None:
        from hypermesh_service.squad_browser import browser_owner
        return await browser_owner(request, secret, tid)
    if not claims or _claimed_tenant(claims) != tid or not claims.get('sub'):
        raise HTTPException(401, 'Bound owner session required')
    fact = await identity_context('Bearer ' + secret, UUID(tid), claims['sub'])
    return dict(tenant_id=tid, owner_id=str(fact.user_id))


async def change(request, bot_id, transition):
    try:
        return await store.change(tenant(request), str(bot_id), transition)
    except policy.Refused as exc:
        raise HTTPException(409, str(exc)) from None


def status_transition(operation, **kwargs):
    def apply(state):
        now = time.time()
        state = operation(state, now=now, **kwargs)
        return state, policy.public_status(state, now=now)
    return apply


@router.post('', status_code=201)
async def enroll(body: Enrollment, request: Request):
    auth = await owner(request)
    secret = 'hm_bot_' + secrets.token_hex(32)
    now = time.time()
    try:
        state = policy.enroll(bot_id=str(uuid4()), **auth, secret=secret,
                              **body.model_dump(), now=now)
    except policy.Refused as exc:
        raise HTTPException(422, str(exc)) from None
    await store.create(state)
    return dict(bot=policy.public_status(state, now=now), credential=secret)


@router.get('')
async def list_bots(request: Request, after: UUID | None = None):
    auth = await owner(request)
    return await store.list_owned(**auth, after=str(after) if after else None)


@router.post('/{bot_id}/recreate', status_code=201)
async def recreate(bot_id: UUID, body: Recreation, request: Request):
    initial = await owner(request)
    async def authorize():
        current = await owner(request)
        if current != initial:
            raise HTTPException(403, 'Owner authority changed')
        return current
    def transition(state, auth):
        now = time.time()
        secret = 'hm_bot_' + secrets.token_hex(32)
        parent, child = policy.recreate(state, **auth, **body.model_dump(mode='json'),
            bot_id=str(uuid4()), secret=secret, assignment_id=str(uuid4()), now=now)
        return parent, child, dict(bot=policy.public_status(child, now=now), credential=secret)
    try:
        return await store.recreate(initial['tenant_id'], str(bot_id), authorize, transition)
    except policy.Refused as exc:
        raise HTTPException(409, str(exc)) from None


@router.post('/{bot_id}/assignment')
async def assign(bot_id: UUID, body: Assignment, request: Request):
    auth = await owner(request)
    return await change(request, bot_id, status_transition(policy.assign,
                        **auth, **body.model_dump(mode='json')))


@router.post('/{bot_id}/control')
async def control(bot_id: UUID, body: Control, request: Request):
    auth = await owner(request)
    return await change(request, bot_id, status_transition(policy.control,
                        **auth, **body.model_dump()))


@router.post('/{bot_id}/tasks')
async def dispatch(bot_id: UUID, body: Task, request: Request):
    auth = await owner(request)
    return await change(request, bot_id, status_transition(policy.dispatch,
                        **auth, **body.model_dump(mode='json')))


@router.post('/{bot_id}/tasks/{task_id}/cancel')
async def cancel(bot_id: UUID, task_id: UUID, request: Request):
    auth = await owner(request)
    return await change(request, bot_id, status_transition(policy.cancel,
                        **auth, task_id=str(task_id)))


@router.post('/{bot_id}/agent/heartbeat')
async def heartbeat(bot_id: UUID, body: Heartbeat, request: Request):
    return await change(request, bot_id, status_transition(policy.heartbeat,
                        secret=bearer_secret(request), **body.model_dump(mode='json')))


@router.post('/{bot_id}/agent/claim')
async def claim(bot_id: UUID, body: Claim, request: Request):
    def apply(state):
        now = time.time()
        updated, task = policy.claim(state, secret=bearer_secret(request),
                                    connection_id=str(body.connection_id), now=now,
                                    forum_prompt=body.forum_prompt)
        deadline = min(now + policy.HEARTBEAT_SECONDS,
                       (updated['heartbeat_at'] or 0) + policy.HEARTBEAT_SECONDS,
                       (updated['assignment'] or {}).get('expires_at', 0))
        return updated, dict(task=task, authorized_until=deadline,
                             bot=policy.public_status(updated, now=now))
    return await change(request, bot_id, apply)


@router.post('/{bot_id}/agent/complete')
async def complete(bot_id: UUID, body: Completion, request: Request):
    return await change(request, bot_id, status_transition(policy.finish,
                        secret=bearer_secret(request), **body.model_dump(mode='json')))

# These routes reuse the same assignment store and current enrolled-host owner.
from hypermesh_service.bot_machine_routes import router as machine_router
router.include_router(machine_router)
from hypermesh_service.bot_phone_routes import router as phone_router
router.include_router(phone_router)
from hypermesh_service.bot_continue_routes import router as continue_router
router.include_router(continue_router)
from hypermesh_service.bot_forum_routes import router as forum_router
router.include_router(forum_router)
from hypermesh_service.bot_remote_agent_routes import router as remote_agent_router
router.include_router(remote_agent_router)
