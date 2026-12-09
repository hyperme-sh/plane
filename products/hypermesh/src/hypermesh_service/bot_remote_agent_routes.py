"""Owner-issued remote-agent enrollment and exact operation admission."""
import secrets
import time
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy import select

from hypermesh_service import bot_assignment as bots, bot_remote_agent as policy
from hypermesh_service.bot_phone_routes import Grant, Operation, current_host, change
from hypermesh_service.bot_forum_routes import current_execution
from hypermesh_service.bot_squad_model import (
    ModelRoute, Project, SquadModelGrant, lease_deadline, require_project_slot,
)
from hypermesh_service.domain.models import LeaseKind
from hypermesh_service.models import HypermeshLease
from hypermesh_service.shared_capacity import require_shared_reservation
from hypermesh_service.site_auth import bearer_secret

router = APIRouter()


class RemoteGrant(Grant):
    squad: SquadModelGrant | None = None


class RemoteOperation(Operation):
    model_lease_id: UUID | None = None
    project_id: Project | None = None
    model_route: ModelRoute | None = None


async def require_model_lease(session, authority, tenant_id, owner_id, binding, lease_id):
    lease_table = HypermeshLease
    lease = await session.scalar(select(lease_table).where(
        lease_table.id == lease_id, lease_table.tenant_id == tenant_id,
        lease_table.renter_user_id == UUID(owner_id), lease_table.device_id == UUID(binding['device_id']),
        lease_table.host_org_id == UUID(binding['organization_id']),
        lease_table.status == 'active', lease_table.self_use.is_(True), lease_table.gross_cents == 0,
        lease_table.ended_at.is_(None), lease_table.failed_at.is_(None), lease_table.close_requested_at.is_(None),
        lease_table.catalog_id.is_not(None),
    ))
    if lease is None:
        raise HTTPException(403, 'Active owner model lease required')
    if authority is None or not authority.covers(lease):
        raise HTTPException(503, 'Model host shared capacity authority unavailable')
    await authority.require_reservation(lease)


async def renter_model_lease(session, store, tenant, owner, lease_id, *, active):
    query = select(HypermeshLease).where(
        HypermeshLease.id == lease_id, HypermeshLease.tenant_id == tenant,
        HypermeshLease.renter_user_id == UUID(owner),
        HypermeshLease.kind == LeaseKind.P2_LOADED_MODEL.value,
        HypermeshLease.catalog_id.is_not(None), HypermeshLease.device_id.is_not(None),
        HypermeshLease.host_org_id.is_not(None),
    )
    if active:
        query = query.where(
            HypermeshLease.status == 'active', HypermeshLease.ended_at.is_(None),
            HypermeshLease.failed_at.is_(None), HypermeshLease.close_requested_at.is_(None),
        )
    lease = await session.scalar(query)
    if lease is None:
        raise HTTPException(403, 'Owned model lease required')
    if active:
        from hypermesh_service import client_machines as clients
        if await clients.subject_banned(session, tenant, devices=(lease.device_id,)):
            raise HTTPException(403, 'Model lease Host is banned')
        await require_shared_reservation(store, lease)
    return lease


@router.post('/{bot_id}/remote-agent/enrollment', status_code=201)
async def enroll(bot_id: UUID, request: Request, response: Response):
    from hypermesh_service import client_machines as clients
    clients.private(response)
    who = await clients.owner(request)
    tid = UUID(who['tenant_id'])
    device_id, enrollment_id = str(uuid4()), str(uuid4())
    secret = 'hm_rag_' + secrets.token_hex(32)

    async def authorize(session, state):
        bots.owner(state, tenant_id=str(tid), owner_id=who['owner_id'])
        await current_execution(session, tid, state)

    def transition(state, _):
        updated = policy.enroll(
            state, tenant_id=str(tid), owner_id=who['owner_id'], owner_sub=who['owner_sub'],
            device_id=device_id, enrollment_id=enrollment_id, secret=secret, now=time.time(),
        )
        return updated, {'version': 1, 'device_id': device_id, 'enrollment_id': enrollment_id,
                         'credential': secret}

    return await change(request, bot_id, transition, authorize)


@router.post('/{bot_id}/remote-agent/grant')
async def grant(bot_id: UUID, body: RemoteGrant, request: Request, response: Response):
    from hypermesh_service import client_machines as clients
    clients.private(response)
    who = await clients.owner(request)
    tid = UUID(who['tenant_id'])

    async def authorize(session, state):
        bots.owner(state, tenant_id=str(tid), owner_id=who['owner_id'])
        if body.revoke:
            return
        scope = await current_execution(session, tid, state)
        if body.squad is None:
            if scope is not None:
                raise HTTPException(403, 'Sponsor model grant required')
            return
        bound_forum = (scope or {}).get('forum_id') or (scope or {}).get('forum')
        if bound_forum != body.squad.project_id:
            raise HTTPException(403, 'Sponsor project differs')
        lease = await renter_model_lease(
            session, request.app.state.hm_store, tid, who['owner_id'],
            body.squad.model_lease_id, active=True,
        )
        if lease.catalog_id != body.squad.model_route or body.expires_at > await lease_deadline(
                session, lease, time.time()):
            raise HTTPException(403, 'Sponsor model route or expiry differs')

    def transition(state, _):
        updated = policy.grant(
            state, tenant_id=str(tid), owner_id=who['owner_id'], owner_sub=who['owner_sub'],
            **body.model_dump(mode='json', exclude={'version'}), now=time.time(),
        )
        return updated, {'version': 1, 'revoked': body.revoke}

    return await change(request, bot_id, transition, authorize)


@router.post('/{bot_id}/remote-agent/operation')
async def operation(bot_id: UUID, body: RemoteOperation, request: Request, response: Response):
    from hypermesh_service import client_machines as clients
    clients.private(response)
    tid = clients.tenant(request)
    secret = bearer_secret(request)
    try:
        policy.credential_digest(secret)
    except bots.Refused:
        raise HTTPException(401, 'Enrolled remote-agent credential required') from None

    async def authorize(session, state):
        client = policy.authenticate(state, device_id=str(body.device_id),
                                     enrollment_id=str(body.enrollment_id), secret=secret)
        lease = None
        deadline = None
        grant_scope = (client['grant'] or {}).get('squad')
        if client['host'].get('renter_container'):
            scope = await current_execution(session, tid, state, client_device=str(body.device_id))
            if grant_scope is None:
                raise HTTPException(403, 'Sponsor model grant required')
            if body.model_lease_id is None or not body.model_lease_id.int:
                raise HTTPException(403, 'Owned model lease required')
            lease = await renter_model_lease(
                session, request.app.state.hm_store, tid, state['owner_id'], body.model_lease_id,
                active=body.command != 'cancel',
            )
            forum = scope.get('forum_id') or scope.get('forum')
            if (forum, str(body.model_lease_id), lease.catalog_id) != (
                    grant_scope['project_id'], grant_scope['model_lease_id'], grant_scope['model_route']):
                raise HTTPException(403, 'Sponsor model route differs')
            if body.command != 'cancel':
                deadline = await lease_deadline(session, lease, time.time())
            if body.command == 'begin':
                await require_project_slot(session, tid, forum, str(body.operation_id), time.time())
        else:
            await clients.current_owner(session, {
                'tenant_id': state['tenant_id'], 'owner_id': state['owner_id'],
                'owner_sub': client['host']['owner_sub'], 'device_id': str(body.device_id),
            })
            await current_host(session, tid, state)
            if client['host'].get('require_shared_model_lease'):
                if body.model_lease_id is None or not body.model_lease_id.int:
                    raise HTTPException(403, 'Owner model lease required')
                if body.command != 'cancel':
                    await require_model_lease(session, request.app.state.hm_store.shared_capacity, tid,
                                              state['owner_id'], client['host'], body.model_lease_id)
        return lease, deadline

    def transition(state, authority):
        lease, deadline = authority
        updated, fact = policy.operation(
            state, secret=secret, **body.model_dump(mode='json', exclude={'version', 'request_id'}),
            now=time.time(), lease_expires_at=deadline,
        )
        if lease is not None:
            fact.update(device_id=str(lease.device_id), organization_id=str(lease.host_org_id))
        return updated, {**fact, 'request_id': str(body.request_id)}

    async with clients.proof_budget(request, tid):
        return await change(request, bot_id, transition, authorize)
