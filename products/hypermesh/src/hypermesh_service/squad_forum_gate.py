"""Shared admission gate for bot forum routes."""
from __future__ import annotations

import time
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hypermesh_service.models import HypermeshLease
from hypermesh_service.squad_account_link import active_link_for_sea
from hypermesh_service.squad_acl import load_delegation, verify_delegation_for_forum
from hypermesh_service.squad_bot_binding import require_binding

_MISMATCH = HTTPException(403, detail={'code': 'squad_resource_owner_mismatch', 'detail': 'Resource owner differs'})


async def _verify_linked_resources(
    session: AsyncSession,
    *,
    bot_state: dict,
    tenant_id: str,
    link: dict,
    device_id: str | None = None,
) -> None:
    if str(bot_state['tenant_id']) != tenant_id:
        raise _MISMATCH
    if str(bot_state['owner_id']) != str(link['owner_id']):
        raise _MISMATCH
    resolved_device = device_id
    if resolved_device is None:
        for binding in (bot_state.get('machine_binding'), bot_state.get('container_binding')):
            if isinstance(binding, dict) and binding.get('device_id'):
                resolved_device = binding['device_id']
                break
    if resolved_device is None:
        return
    lease = await session.scalar(
        select(HypermeshLease)
        .where(
            HypermeshLease.tenant_id == UUID(tenant_id),
            HypermeshLease.device_id == UUID(resolved_device),
            HypermeshLease.status.in_(('starting', 'active')),
            HypermeshLease.ended_at.is_(None),
            HypermeshLease.failed_at.is_(None),
            HypermeshLease.close_requested_at.is_(None),
        )
        .order_by(HypermeshLease.created_at.desc())
        .limit(1)
    )
    if lease is None:
        return
    if str(lease.tenant_id) != tenant_id:
        raise _MISMATCH
    # Product: lease payer is the renter user on the active lease row.
    if str(lease.renter_user_id) != str(link['owner_id']):
        raise _MISMATCH


async def require_squad_forum_admission(
    session: AsyncSession,
    *,
    tenant_id: str,
    owner_id: str,
    bot_id: str,
    forum_id: str,
    delegation_id: str,
    agent_principal: str,
    owner_control: bool,
    bot_state: dict,
    device_id: str | None = None,
    recheck_expiry: bool = False,
) -> str:
    delegation = await load_delegation(delegation_id, forum_id=forum_id)
    owner_sea = delegation.record['principal']
    from hypermesh_service.squad_sociacl import enrollment_nonce_prefix
    if not delegation.record['nonce'].startswith(enrollment_nonce_prefix(forum_id)):
        raise HTTPException(403, detail={'code': 'squad_delegation_wrong_forum', 'detail': 'Delegation forum differs'})
    if owner_control:
        if delegation.record['agent'] == delegation.record['principal']:
            raise HTTPException(403, detail={'code': 'squad_owner_control_required', 'detail': 'Owner control required'})
    else:
        verify_delegation_for_forum(delegation, forum_id=forum_id, agent=agent_principal)
    link = await active_link_for_sea(session, tenant_id, owner_sea)
    if link is None:
        raise HTTPException(403, detail={'code': 'squad_account_link_missing', 'detail': 'Account link required'})
    if link.get('revoked_at') is not None:
        raise HTTPException(403, detail={'code': 'squad_account_link_revoked', 'detail': 'Account link revoked'})
    await _verify_linked_resources(session, bot_state=bot_state, tenant_id=tenant_id, link=link, device_id=device_id)
    await require_binding(
        session, tenant_id=tenant_id, forum_id=forum_id, bot_id=bot_id,
        agent_pubkey=agent_principal, owner_sea=owner_sea,
    )
    if recheck_expiry and time.time() >= delegation.record['expiresAt']:
        raise HTTPException(403, detail={'code': 'squad_delegation_expired', 'detail': 'Delegation expired'})
    return owner_sea
