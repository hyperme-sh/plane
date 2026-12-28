"""Squad account-link and bot-binding portal routes."""
from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession
from controlplane_tenancy.db_session import get_session_maker
from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc

from hypermesh_service import bot_routes as bots
from hypermesh_service.squad_account_link import issue_challenge, list_links, revoke_link, submit_link
from hypermesh_service.squad_bot_binding import upsert_binding

router = APIRouter(prefix='/hypermesh/squad', tags=['squad'])


class LinkSubmit(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: Annotated[int, Field(ge=1, le=1)]
    challenge: str = Field(min_length=32, max_length=4096)
    sea_pubkey: str = Field(pattern=r'^[A-Za-z0-9_-]{64}\.[A-Za-z0-9_-]{64}$')
    signature: str = Field(min_length=32, max_length=128)


class BotBinding(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: Annotated[int, Field(ge=1, le=1)]
    forum_id: str = Field(min_length=1, max_length=256, pattern=r'^[!-~]+$')
    bot_id: UUID
    owner_sea_pubkey: str = Field(pattern=r'^[A-Za-z0-9_-]{64}\.[A-Za-z0-9_-]{64}$')
    agent_pubkey: str = Field(pattern=r'^[A-Za-z0-9_-]{64}\.[A-Za-z0-9_-]{64}$')
    issued_at: int = Field(ge=0)
    sig: str = Field(min_length=32, max_length=128)


@router.post('/account-link/challenge')
async def account_link_challenge(request: Request, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    auth = await bots.owner(request)
    async with get_session_maker()() as session:
        async with session.begin():
            await set_current_tenant_id_guc(session, auth['tenant_id'])
            return await issue_challenge(
                session, tenant_id=auth['tenant_id'],
                owner_sub=await _owner_sub(request),
                owner_id=auth['owner_id'],
            )


@router.post('/account-link/submit')
async def account_link_submit(body: LinkSubmit, request: Request, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    auth = await bots.owner(request)
    if getattr(getattr(request, 'state', None), 'squad_principal', body.sea_pubkey) != body.sea_pubkey:
        raise HTTPException(403, 'Squad owner differs')
    async with get_session_maker()() as session:
        async with session.begin():
            await set_current_tenant_id_guc(session, auth['tenant_id'])
            return await submit_link(
                session, tenant_id=auth['tenant_id'],
                owner_sub=await _owner_sub(request), owner_id=auth['owner_id'],
                challenge_token=body.challenge, sea_pubkey=body.sea_pubkey, signature=body.signature,
                signer=getattr(getattr(request, 'state', None), 'squad_signer', None),
            )


@router.get('/account-links')
async def account_links(request: Request, response: Response,
                        include_revoked: bool = Query(False)):
    response.headers['Cache-Control'] = 'no-store'
    auth = await bots.owner(request)
    async with get_session_maker()() as session:
        async with session.begin():
            await set_current_tenant_id_guc(session, auth['tenant_id'])
            links = await list_links(session, auth['tenant_id'], auth['owner_id'], include_revoked=include_revoked)
    return {'version': 1, 'links': links}


@router.delete('/account-links/{link_id}')
async def account_link_delete(link_id: UUID, request: Request, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    auth = await bots.owner(request)
    async with get_session_maker()() as session:
        async with session.begin():
            await set_current_tenant_id_guc(session, auth['tenant_id'])
            await revoke_link(session, auth['tenant_id'], auth['owner_id'], str(link_id))
    return {'version': 1, 'link_id': str(link_id)}


@router.put('/bot-bindings')
async def bot_binding(body: BotBinding, request: Request, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    auth = await bots.owner(request)
    if getattr(getattr(request, 'state', None), 'squad_principal', body.owner_sea_pubkey) != body.owner_sea_pubkey:
        raise HTTPException(403, 'Squad owner differs')
    async with get_session_maker()() as session:
        async with session.begin():
            await set_current_tenant_id_guc(session, auth['tenant_id'])
            return await upsert_binding(
                session, tenant_id=auth['tenant_id'], owner_id=auth['owner_id'],
                owner_sea=body.owner_sea_pubkey,
                forum_id=body.forum_id, bot_id=str(body.bot_id), agent_pubkey=body.agent_pubkey,
                issued_at=body.issued_at, signature=body.sig,
                signer=getattr(getattr(request, 'state', None), 'squad_signer', None),
            )


async def _owner_sub(request: Request) -> str:
    if getattr(getattr(request, 'state', None), 'squad_subject', None):
        return request.state.squad_subject
    from hypermesh_service.lease_auth import _tenant_session_claims
    from hypermesh_service.site_auth import bearer_secret
    claims = _tenant_session_claims(bearer_secret(request) or '')
    sub = claims.get('sub') if claims else None
    if not isinstance(sub, str) or not sub:
        raise HTTPException(401, 'Bound owner session required')
    return sub