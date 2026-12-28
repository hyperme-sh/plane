"""Forum intent ingress with Squad account link, ACL delegation and bot bindings."""
import time
from collections import deque
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from hypermesh_service import bot_forum, bot_worker_grants
from hypermesh_service.bot_phone_routes import current_host
from hypermesh_service.squad_forum_gate import require_squad_forum_admission
from hypermesh_service.squad_sociacl import publication_signing_bytes, verify_sea_signature

router = APIRouter()

DELEGATION_ID = Field(pattern=r'^[0-9a-f]{64}$')


class Scope(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: Literal[1]
    forum_id: str = Field(min_length=1, max_length=256, pattern=r'^[!-~]+$')
    delegation_id: str = DELEGATION_ID
    source_task_id: UUID
    assignment_id: UUID
    session_id: UUID


class TaskStatus(BaseModel):
    version: Literal[1]
    task_id: UUID
    status: Literal['queued', 'delivered', 'completed', 'cancelled', 'failed', 'unknown']
    desired: Literal['paused', 'running', 'stopped']


class LocalTask(Scope):
    kind: Literal['local']
    principal: str = Field(pattern=r'^[A-Za-z0-9_-]{64}\.[A-Za-z0-9_-]{64}$')
    workspace: str = Field(min_length=2, max_length=4096)
    submission_base64: str = Field(min_length=1, max_length=64000)
    worker_grant: bot_worker_grants.Grant | None = None


class RemoteTask(Scope):
    kind: Literal['remote-agent']
    principal: str = Field(pattern=r'^[A-Za-z0-9_-]{64}\.[A-Za-z0-9_-]{64}$')
    request_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')


class Control(Scope):
    action: Literal['pause', 'resume'] | None = None


class ArtifactPublication(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: Literal[1]
    forum_id: str = Field(min_length=1, max_length=256, pattern=r'^[!-~]+$')
    delegation_id: str = DELEGATION_ID
    task_id: UUID
    assignment_id: UUID
    session_id: UUID
    delivery_id: UUID
    principal: str = Field(pattern=r'^[A-Za-z0-9_-]{64}\.[A-Za-z0-9_-]{64}$')
    artifact_kind: Literal['brief', 'workbook', 'preview']
    digest: str = Field(pattern=r'^[a-f0-9]{64}$')
    signature: str = Field(pattern=r'^[A-Za-z0-9_-]{128}$')


@router.post('/{bot_id}/forum/tasks')
async def task(bot_id: UUID, body: Annotated[LocalTask | RemoteTask, Field(discriminator='kind')],
               request: Request, response: Response):
    from hypermesh_service import bot_routes as bots
    response.headers['Cache-Control'] = 'no-store'
    auth = await bots.owner(request)
    tid = auth['tenant_id']
    task_id = bot_forum.intent_id(tid, body.forum_id, str(body.source_task_id))

    async def authorize(session, state):
        bots.policy.owner(state, **auth)
        await require_squad_forum_admission(
            session, tenant_id=tid, owner_id=auth['owner_id'], bot_id=str(bot_id),
            forum_id=body.forum_id, delegation_id=body.delegation_id,
            agent_principal=body.principal, owner_control=False, bot_state=state,
        )
        await current_execution(session, UUID(tid), state, forum_id=body.forum_id)

    def transition(state, _):
        return bot_forum.admit(state, **auth, task_id=task_id, now=time.time(),
                               **body.model_dump(mode='json', exclude={'version'}))

    try:
        return await bots.store.change(tid, str(bot_id), transition,
                                       authorize=authorize, forum_intent=task_id)
    except bots.policy.Refused as exc:
        raise HTTPException(409, str(exc)) from None


class RevokeWorkerGrant(bot_worker_grants.ScopeModel):
    version: Literal[1]
    project_id: bot_worker_grants.Project
    source_task_id: UUID
    grant_id: UUID


@router.post('/{bot_id}/forum/worker-grant/revoke')
async def revoke_worker_grant(bot_id: UUID, body: RevokeWorkerGrant, request: Request, response: Response):
    from hypermesh_service import bot_routes as bots
    response.headers['Cache-Control'] = 'no-store'
    auth = await bots.owner(request)
    task_id = bot_forum.intent_id(auth['tenant_id'], body.project_id, str(body.source_task_id))

    def transition(state):
        updated = bot_worker_grants.revoke(state, **auth, task_id=task_id,
                                           grant_id=str(body.grant_id), now=time.time())
        return updated, {'version': 1, 'grant_id': str(body.grant_id), 'revoked': True}

    return await bots.change(request, bot_id, transition)


@router.post('/{bot_id}/forum/task-status', operation_id='readSquadTaskStatus')
async def task_status(bot_id: UUID, body: Scope, request: Request, response: Response) -> TaskStatus:
    """Read one already delegated task as its owner. There is no control action."""
    from hypermesh_service import bot_routes as bots
    response.headers['Cache-Control'] = 'no-store'
    auth = await bots.owner(request)
    tid = auth['tenant_id']
    task_id = bot_forum.intent_id(tid, body.forum_id, str(body.source_task_id))
    denied = HTTPException(403, detail={'code': 'squad_task_unavailable'},
                           headers={'Cache-Control': 'no-store'})
    try:
        async with bots.store.read_owned(**auth, bot_id=str(bot_id)) as (session, state):
            principal = _forum_principal(state, task_id, body)
            if not principal or state['tasks'][task_id].get('forum_delegation_id') != body.delegation_id:
                raise denied
            await current_execution(session, UUID(tid), state, forum_id=body.forum_id)
            await require_squad_forum_admission(
                session, **auth, bot_id=str(bot_id), forum_id=body.forum_id,
                delegation_id=body.delegation_id, agent_principal=principal,
                owner_control=False, bot_state=state, recheck_expiry=True,
            )
            now = time.time()
            bot_forum.require_assignment(state, str(body.assignment_id), str(body.session_id), now)
            fact = bot_forum.status(state, task_id=task_id, now=now)
            return TaskStatus(version=1, task_id=task_id, status=fact['status'], desired=fact['desired'])
    except bots.policy.Refused:
        raise denied from None
    except HTTPException as exc:
        if exc.status_code in (403, 404, 409):
            raise denied from None
        raise


@router.post('/{bot_id}/forum/control')
async def control(bot_id: UUID, body: Control, request: Request, response: Response):
    from hypermesh_service import bot_routes as bots
    response.headers['Cache-Control'] = 'no-store'
    auth = await bots.owner(request)
    task_id = bot_forum.intent_id(auth['tenant_id'], body.forum_id, str(body.source_task_id))

    async def authorize(session, state):
        bots.policy.owner(state, **auth)
        principal = _forum_principal(state, task_id, body)
        if principal is None:
            raise HTTPException(403, detail={'code': 'squad_delegation_wrong_bot', 'detail': 'Forum assignment required'})
        await require_squad_forum_admission(
            session, tenant_id=auth['tenant_id'], owner_id=auth['owner_id'], bot_id=str(bot_id),
            forum_id=body.forum_id, delegation_id=body.delegation_id,
            agent_principal=principal, owner_control=body.action in ('pause', 'resume'), bot_state=state,
        )
        await current_execution(session, UUID(auth['tenant_id']), state, forum_id=body.forum_id)

    def transition(state, _):
        return bot_forum.control(
            state, **auth, task_id=task_id, now=time.time(),
            **body.model_dump(mode='json', exclude={'version', 'delegation_id'}),
        )

    try:
        return await bots.store.change(auth['tenant_id'], str(bot_id), transition, authorize=authorize)
    except bots.policy.Refused as exc:
        raise HTTPException(409, str(exc)) from None


def _forum_principal(state, task_id, scope):
    task = state.get('tasks', {}).get(task_id, {})
    forum = task.get('forum') or {}
    if (task.get('assignment_id') == str(scope.assignment_id) and task.get('session_id') == str(scope.session_id)
            and forum.get('id') == scope.forum_id and forum.get('source_task_id') == str(scope.source_task_id)):
        return forum.get('principal')
    return None


# Per worker. A single bounded window also covers requests with unknown principals.
_publication_attempts: deque[tuple[float, str]] = deque()
_PUBLICATIONS_PER_SECOND = 64
_PUBLICATIONS_PER_SOURCE = 16


def reserve_publication_verification(source: str):
    now = time.monotonic()
    while _publication_attempts and _publication_attempts[0][0] <= now - 1:
        _publication_attempts.popleft()
    if (len(_publication_attempts) >= _PUBLICATIONS_PER_SECOND
            or sum(peer == source for _, peer in _publication_attempts) >= _PUBLICATIONS_PER_SOURCE):
        raise HTTPException(429, 'Publication verifier busy', headers={'Retry-After': '1'})
    _publication_attempts.append((now, source))


@router.post('/{bot_id}/forum/publications', openapi_extra={'security': []})
async def publish_artifact(bot_id: UUID, body: ArtifactPublication, request: Request, response: Response):
    from hypermesh_service import bot_routes as bots

    response.headers['Cache-Control'] = 'no-store'
    tenant = bots.tenant(request)
    bot = str(bot_id)
    publication = body.model_dump(mode='json', exclude={'version', 'signature'})
    reserve_publication_verification(request.client.host if request.client else "unknown")
    signed = publication_signing_bytes(tenant_id=tenant, bot_id=bot, **publication)
    if not verify_sea_signature(body.principal, body.signature, signed):
        raise HTTPException(403, 'Artifact publication signature differs')

    async def authorize(session, state):
        task = state['tasks'].get(publication['task_id'], {})
        if (task.get('forum_delegation_id') != body.delegation_id
                or task.get('forum', {}).get('principal') != body.principal):
            raise bots.policy.Refused('Original delivery delegation required')
        await current_execution(session, UUID(tenant), state, forum_id=body.forum_id)
        return await require_squad_forum_admission(
            session, tenant_id=tenant, owner_id=state['owner_id'], bot_id=bot,
            forum_id=body.forum_id, delegation_id=body.delegation_id,
            agent_principal=body.principal, owner_control=False, bot_state=state, recheck_expiry=True,
        )

    def transition(state, _):
        updated = bot_forum.authorize_artifact_publication(state, **publication, now=time.time())
        return updated, {'version': 1, 'digest': body.digest}

    try:
        return await bots.store.change(tenant, bot, transition, authorize=authorize)
    except bots.policy.Refused as exc:
        raise HTTPException(409, str(exc)) from None


async def current_execution(session, tid, state, *, forum_id=None, check_machine_owner=False, client_device=None):
    from hypermesh_service import client_machines as clients

    container = state.get('container_binding')
    if container:
        if state['tenant_id'] != str(tid) or (forum_id is not None and forum_id != container.get('forum_id')):
            raise HTTPException(403, 'Approved container forum differs')
        await clients.current_owner(session, {
            'tenant_id': str(tid), 'owner_id': state['owner_id'],
            'owner_sub': container['owner_sub'], 'device_id': client_device,
        })
        return container
    await current_host(session, tid, state)
    if check_machine_owner:
        binding = state['machine_binding']
        await clients.current_owner(session, {
            'tenant_id': str(tid), 'owner_id': state['owner_id'],
            'owner_sub': binding['owner_sub'], 'device_id': binding['device_id'],
        })


class ContainerBinding(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: Literal[1]
    forum_id: str = Field(min_length=1, max_length=256, pattern=r'^[!-~]+$')
    delegation_id: str = DELEGATION_ID
    principal: str = Field(pattern=r'^[A-Za-z0-9_-]{64}\.[A-Za-z0-9_-]{64}$')
    device_id: UUID | None = None


@router.post('/{bot_id}/forum/container-binding')
async def bind_container(bot_id: UUID, body: ContainerBinding, request: Request, response: Response):
    from hypermesh_service import bot_machine, bot_machine_routes, bot_routes as bots
    from hypermesh_service.site_auth import bearer_secret

    response.headers['Cache-Control'] = 'no-store'
    auth = await bots.owner(request)
    claims = bots._tenant_session_claims(bearer_secret(request))
    if not claims or not claims.get('sub'):
        raise HTTPException(403, 'Bound container owner required')
    binding = None
    if body.device_id is not None:
        binding = await bot_machine_routes.registration(auth['tenant_id'], body.device_id)
        if claims['sub'] != binding['owner_sub']:
            raise HTTPException(403, 'Registered machine owner required')

    async def authorize(session, state):
        bots.policy.owner(state, **auth)
        await require_squad_forum_admission(
            session, tenant_id=auth['tenant_id'], owner_id=auth['owner_id'], bot_id=str(bot_id),
            forum_id=body.forum_id, delegation_id=body.delegation_id,
            agent_principal=body.principal, owner_control=False, bot_state=state,
            device_id=str(body.device_id) if body.device_id is not None else None,
        )
        if binding is None:
            from hypermesh_service import client_machines as clients
            await clients.current_owner(session, {**auth, 'owner_sub': claims['sub']})
        else:
            await current_host(session, UUID(auth['tenant_id']), {**state, 'machine_binding': binding})

    def transition(state, _):
        if binding is None:
            updated = bot_machine.bind_container(
                state, **auth, owner_sub=claims['sub'], forum_id=body.forum_id, now=time.time(),
            )
            return updated, {'version': 1, 'forum_id': body.forum_id}
        updated = bot_machine.bind(
            state, **auth, **binding, forum_id=body.forum_id, now=time.time(),
            require_shared_model_lease=False,
        )
        return updated, {'version': 1, 'forum_id': body.forum_id, 'device_id': binding['device_id']}

    try:
        return await bots.store.change(auth['tenant_id'], str(bot_id), transition, authorize=authorize)
    except bots.policy.Refused as exc:
        raise HTTPException(409, str(exc)) from None
