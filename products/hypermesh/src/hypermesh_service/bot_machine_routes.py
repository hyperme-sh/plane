"""Machine-only current assignment checks for Conductor and read-only previews."""
import time
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from hypermesh_service import bot_machine as policy, bot_worker_grants
from hypermesh_service.machine_identity import identity_session, runtime_identity
from hypermesh_service.models import HypermeshHostRegistration
from hypermesh_service.site_auth import bearer_secret

router = APIRouter()


class Binding(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: Literal[1]
    device_id: UUID


class Context(Binding):
    request_id: UUID
    assignment_id: UUID
    session_id: UUID


class Operation(Context):
    task_id: UUID
    operation_id: UUID
    request_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    command: Literal['begin', 'check', 'complete', 'cancel']


async def registration(tenant_id, device_id):
    async with identity_session(UUID(tenant_id), write=False) as session:
        row = await session.scalar(select(HypermeshHostRegistration).where(
            HypermeshHostRegistration.tenant_id == UUID(tenant_id),
            HypermeshHostRegistration.device_id == device_id,
            HypermeshHostRegistration.state == 'completed',
        ).execution_options(populate_existing=True))
        if row is None or not row.owner_sub or not row.host_org_id:
            raise HTTPException(403, 'Completed owner registration required')
        return dict(device_id=str(device_id), owner_sub=row.owner_sub,
                    organization_id=str(row.host_org_id))


@router.post('/{bot_id}/machine/binding')
async def bind(bot_id: UUID, body: Binding, request: Request, response: Response):
    from hypermesh_service import bot_routes as bots
    response.headers['Cache-Control'] = 'no-store'
    auth = await bots.owner(request)
    claims = bots._tenant_session_claims(bearer_secret(request))
    bound = await registration(auth['tenant_id'], body.device_id)
    if not claims or claims.get('sub') != bound['owner_sub']:
        raise HTTPException(403, 'Registered machine owner required')
    def change(state):
        updated = policy.bind(state, **auth, **bound, now=time.time())
        return updated, {'version': 1, 'device_id': bound['device_id']}
    return await bots.change(request, bot_id, change)


async def identity(request, body):
    from hypermesh_service import bot_routes as bots
    secret = bearer_secret(request) or ''
    if not secret.startswith('hm_msi_'):
        raise HTTPException(401, 'Enrolled machine identity required')
    device = await runtime_identity(request, secret, body.device_id)
    if device != body.device_id:
        raise HTTPException(403, 'Machine identity differs')
    bound = await registration(bots.tenant(request), device)
    return {**bound, 'assignment_id': str(body.assignment_id), 'session_id': str(body.session_id)}


@router.post('/{bot_id}/machine/context')
async def context(bot_id: UUID, body: Context, request: Request, response: Response):
    from hypermesh_service import bot_routes as bots
    response.headers['Cache-Control'] = 'no-store'
    bound = await identity(request, body)
    def change(state):
        fact = policy.context(state, **bound, now=time.time())
        return state, {**fact, 'request_id': str(body.request_id)}
    return await bots.change(request, bot_id, change)


@router.post('/{bot_id}/machine/operation')
async def operation(bot_id: UUID, body: Operation, request: Request, response: Response):
    from hypermesh_service import bot_routes as bots
    response.headers['Cache-Control'] = 'no-store'
    bound = await identity(request, body)
    def change(state):
        updated, fact = policy.operation(state, identity=bound, task_id=str(body.task_id),
            operation_id=str(body.operation_id), request_sha256=body.request_sha256,
            command=body.command, now=time.time(),money_capable=request.headers.get('X-Conductor-Spend-Admission')=='1')
        return updated, {**fact, 'request_id': str(body.request_id)}
    return await bots.change(request, bot_id, change)


class OwnerPrompt(Context):
    task_id: UUID
    request_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')


@router.post('/{bot_id}/owner-prompt')
async def owner_prompt(bot_id: UUID, body: OwnerPrompt, request: Request, response: Response):
    from hypermesh_service import bot_routes as bots
    response.headers['Cache-Control'] = 'no-store'
    auth = await bots.owner(request)
    claims = bots._tenant_session_claims(bearer_secret(request))
    bound = await registration(auth['tenant_id'], body.device_id)
    if not claims or claims.get('sub') != bound['owner_sub']:
        raise HTTPException(403, 'Registered machine owner required')
    identity = {**bound, 'assignment_id':str(body.assignment_id), 'session_id':str(body.session_id)}
    def change(state):
        updated, fact = policy.admit_prompt(state, **auth, identity=identity,
            task_id=str(body.task_id), request_sha256=body.request_sha256, now=time.time())
        return updated, {**fact, 'request_id':str(body.request_id)}
    return await bots.change(request, bot_id, change)


@router.post('/{bot_id}/machine/access-context')
async def access_context(bot_id: UUID, body: Context, request: Request, response: Response):
    from hypermesh_service import bot_routes as bots
    response.headers['Cache-Control'] = 'no-store'
    bound = await identity(request, body)
    def change(state):
        fact = policy.active_context(state, **bound, now=time.time())
        return state, {**fact, 'request_id': str(body.request_id)}
    return await bots.change(request, bot_id, change)


class CodingTask(Context):
    task_id: UUID
    workspace: str = Field(min_length=2, max_length=4096)
    submission_base64: str = Field(min_length=1, max_length=64000)


class CodingClaim(Context):
    worker_generation: bot_worker_grants.Generation | None = None
    task_id: UUID | None = None
    workspace: str = Field(min_length=2, max_length=4096)


@router.post('/{bot_id}/coding-tasks')
async def coding_task(bot_id: UUID, body: CodingTask, request: Request, response: Response):
    from hypermesh_service import bot_routes as bots, bot_coding as coding
    response.headers['Cache-Control'] = 'no-store'
    auth = await bots.owner(request)
    claims = bots._tenant_session_claims(bearer_secret(request))
    registered = await registration(auth['tenant_id'], body.device_id)
    if not claims or claims.get('sub') != registered['owner_sub']:
        raise HTTPException(403, 'Registered machine owner required')
    bound = {**registered, 'assignment_id': str(body.assignment_id), 'session_id': str(body.session_id)}
    def change(state):
        now = time.time()
        updated = coding.admit(state, **auth, identity=bound, task_id=str(body.task_id),
            project=body.workspace, submission_base64=body.submission_base64, now=now)
        return updated, bots.policy.public_status(updated, now=now)
    return await bots.change(request, bot_id, change)


class WorkerGrantCheck(Context):
    project_id: bot_worker_grants.Project
    task_id: UUID
    grant_id: UUID
    delivery_id: UUID
    worker_generation: bot_worker_grants.Generation
    command: Literal['check', 'finish'] = 'check'


@router.post('/{bot_id}/machine/worker-grant')
async def worker_grant(bot_id: UUID, body: WorkerGrantCheck, request: Request, response: Response):
    from hypermesh_service import bot_routes as bots
    from hypermesh_service.bot_forum_routes import current_execution
    from hypermesh_service.squad_forum_gate import require_squad_forum_admission

    response.headers['Cache-Control'] = 'no-store'
    bound = await identity(request, body)
    tenant_id = bots.tenant(request)
    scope = body.model_dump(mode='json', include={
        'project_id', 'task_id', 'grant_id', 'delivery_id', 'worker_generation',
    })

    finishing = body.command == 'finish'

    async def authorize(session, state):
        task, _ = bot_worker_grants.current(state, identity=bound, now=time.time(),
                                            finishing=finishing, **scope)
        await require_squad_forum_admission(
            session, tenant_id=tenant_id, owner_id=state['owner_id'], bot_id=str(bot_id),
            forum_id=body.project_id, delegation_id=task['worker_grant']['delegation_id'],
            agent_principal=task['forum']['principal'], owner_control=False,
            bot_state=state, device_id=bound['device_id'],
        )
        await current_execution(session, UUID(tenant_id), state, forum_id=body.project_id)

    def transition(state, _):
        now = time.time()
        task, fact = bot_worker_grants.current(state, identity=bound, now=now, finishing=finishing, **scope)
        if finishing:
            state, fact = bot_worker_grants.finish(state, task=task, fact=fact, now=now)
        return state, {**fact, 'request_id': str(body.request_id)}

    try:
        return await bots.store.change(tenant_id, str(bot_id), transition, authorize=authorize)
    except bots.policy.Refused as exc:
        raise HTTPException(409, str(exc)) from None


@router.post('/{bot_id}/machine/coding-claim')
async def coding_claim(bot_id: UUID, body: CodingClaim, request: Request, response: Response):
    from hypermesh_service import bot_routes as bots, bot_coding as coding
    response.headers['Cache-Control'] = 'no-store'
    bound = await identity(request, body)
    def change(state):
        updated, result = coding.claim(state, identity=bound, project=body.workspace, now=time.time(), task_id=str(body.task_id) if body.task_id else None, worker_generation=body.worker_generation)
        return updated, {**result, 'request_id': str(body.request_id)}
    return await bots.change(request, bot_id, change)
