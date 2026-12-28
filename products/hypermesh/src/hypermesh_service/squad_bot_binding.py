"""Owner-signed bindings between a forum bot and an agent SEA key."""
from __future__ import annotations

import time
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from hypermesh_service.squad_account_link import active_link_for_sea
from hypermesh_service.squad_sociacl import bot_binding_signing_bytes, verify_sea_signature


async def upsert_binding(session: AsyncSession, *, tenant_id: str, owner_id: str, owner_sea: str,
                         forum_id: str, bot_id: str, agent_pubkey: str, issued_at: int, signature: str,
                         signer: str | None = None) -> dict:
    link = await active_link_for_sea(session, tenant_id, owner_sea, lock=True)
    if link is None or link.get('revoked_at') is not None:
        raise HTTPException(403, detail={'code': 'squad_account_link_missing', 'detail': 'Account link required'})
    if str(link['owner_id']) != owner_id:
        raise HTTPException(403, detail={'code': 'squad_account_link_wrong_account', 'detail': 'Account link owner differs'})
    bytes_ = bot_binding_signing_bytes(
        tenant_id=tenant_id, forum_id=forum_id, bot_id=bot_id,
        owner_sea_pubkey=owner_sea, agent_pubkey=agent_pubkey, issued_at=issued_at,
    )
    if not verify_sea_signature(signer or owner_sea, signature, bytes_):
        raise HTTPException(403, 'Bot binding signature differs')
    now = int(time.time())
    if issued_at > now or now - issued_at > 60 or issued_at < link['linked_at'].timestamp():
        raise HTTPException(409, 'Bot binding issue time differs')
    owned = await session.scalar(
        text('''SELECT 1 FROM visor_bots
            WHERE tenant_id = :tenant AND bot_id = :bot AND owner_id = :owner FOR UPDATE'''),
        {'tenant': tenant_id, 'bot': bot_id, 'owner': owner_id},
    )
    if owned is None:
        raise HTTPException(403, detail={'code': 'squad_resource_owner_mismatch', 'detail': 'Resource owner differs'})
    active = await session.scalar(
        text('''SELECT binding_id FROM squad_bot_bindings
            WHERE tenant_id = :tenant AND forum_id = :forum AND bot_id = :bot AND revoked_at IS NULL'''),
        {'tenant': tenant_id, 'forum': forum_id, 'bot': bot_id},
    )
    if active is not None:
        await session.execute(
            text('''UPDATE squad_bot_bindings SET revoked_at = now()
                WHERE tenant_id = :tenant AND binding_id = :id AND revoked_at IS NULL'''),
            {'tenant': tenant_id, 'id': active},
        )
    binding_id = str(uuid4())
    await session.execute(
        text('''INSERT INTO squad_bot_bindings
            (tenant_id, binding_id, forum_id, bot_id, agent_pubkey, owner_sea_pubkey, issued_at)
            VALUES (:tenant, :binding, :forum, :bot, :agent, :owner, to_timestamp(:at))'''),
        {
            'tenant': tenant_id, 'binding': binding_id, 'forum': forum_id, 'bot': bot_id,
            'agent': agent_pubkey, 'owner': owner_sea, 'at': issued_at,
        },
    )
    return {'version': 1, 'binding_id': binding_id}


async def require_binding(session: AsyncSession, *, tenant_id: str, forum_id: str,
                          bot_id: str, agent_pubkey: str, owner_sea: str) -> None:
    row = (await session.execute(
        text('''SELECT agent_pubkey, owner_sea_pubkey FROM squad_bot_bindings
            WHERE tenant_id = :tenant AND forum_id = :forum AND bot_id = :bot AND revoked_at IS NULL'''),
        {'tenant': tenant_id, 'forum': forum_id, 'bot': bot_id},
    )).mappings().first()
    if row is None:
        raise HTTPException(403, detail={'code': 'squad_bot_binding_missing', 'detail': 'Bot binding required'})
    if row['agent_pubkey'] != agent_pubkey or row['owner_sea_pubkey'] != owner_sea:
        raise HTTPException(403, detail={'code': 'squad_bot_binding_mismatch', 'detail': 'Bot binding differs'})
