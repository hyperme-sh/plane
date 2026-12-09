"""Postgres contract for Squad admission against the renter's own model lease."""

import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from hypermesh_service.models import HypermeshLease
from hypermesh_service.owner_version import bundle_path
from hypermesh_service.squad_forum_gate import require_squad_forum_admission
from hypermesh_service.squad_sociacl import ParsedDelegation, enrollment_nonce_prefix
from test_host_registration_postgres import account, plane

pytestmark = pytest.mark.integration

_OWNER_SEA = 'A' * 64 + '.' + 'B' * 64
_AGENT_SEA = 'C' * 64 + '.' + 'D' * 64
_FORUM = 'squad-forum-contract'
_DELEGATION_ID = 'a' * 64


async def _install_squad_schema(session, raw_connection) -> None:
    present = await session.scalar(
        text("SELECT 1 FROM information_schema.tables WHERE table_name = 'squad_account_links' LIMIT 1"),
    )
    if present is None:
        await raw_connection.driver_connection.execute(
            bundle_path().with_name('0038.sql').read_text() + '\n' + bundle_path().with_name('0049.sql').read_text(),
        )


@pytest.fixture
async def squad_gate(plane):
    client, maker = plane
    renter = await account(maker)
    tenant_id = renter['tenant_id']
    owner_id = str(renter['member_id'])
    device_id = uuid4()
    lease_id = uuid4()
    bot_id = str(uuid4())
    now = int(time.time())
    starts = datetime.fromtimestamp(now, UTC) - timedelta(minutes=1)

    async with maker() as session, session.begin():
        await session.execute(
            text("SELECT set_config('app.current_tenant_id', :tenant, true)"),
            {'tenant': str(tenant_id)},
        )
        connection = await session.connection()
        raw = await connection.get_raw_connection()
        await _install_squad_schema(session, raw)
        session.add(HypermeshLease(
            id=lease_id,
            tenant_id=tenant_id,
            device_id=device_id,
            host_org_id=renter['org_id'],
            renter_user_id=renter['member_id'],
            status='active',
            kind='p2_loaded_model',
            catalog_id='model-fixture',
            class_id='agx-large',
            reserved_hours=1,
            created_at=starts,
            activated_at=starts,
        ))
        await session.execute(
            text('''INSERT INTO squad_account_links
                (tenant_id, link_id, sea_pubkey, owner_id, owner_sub, linked_at)
                VALUES (:tenant, :link, :sea, :owner, :sub, now())'''),
            {
                'tenant': str(tenant_id),
                'link': str(uuid4()),
                'sea': _OWNER_SEA,
                'owner': owner_id,
                'sub': renter['subject'],
            },
        )
        await session.execute(
            text('''INSERT INTO squad_bot_bindings
                (tenant_id, binding_id, forum_id, bot_id, agent_pubkey, owner_sea_pubkey, issued_at)
                VALUES (:tenant, :binding, :forum, :bot, :agent, :owner, now())'''),
            {
                'tenant': str(tenant_id),
                'binding': str(uuid4()),
                'forum': _FORUM,
                'bot': bot_id,
                'agent': _AGENT_SEA,
                'owner': _OWNER_SEA,
            },
        )

    bot_state = {
        'tenant_id': str(tenant_id),
        'owner_id': owner_id,
        'container_binding': {
            'forum_id': _FORUM,
            'owner_sub': renter['subject'],
            'renter_container': True,
            'device_id': str(device_id),
        },
    }
    delegation = ParsedDelegation(
        record={
            'principal': _OWNER_SEA,
            'agent': _AGENT_SEA,
            'nonce': enrollment_nonce_prefix(_FORUM) + ('0' * 32),
        },
        delegation_id=_DELEGATION_ID,
    )
    return {
        'maker': maker,
        'tenant_id': tenant_id,
        'owner_id': owner_id,
        'bot_id': bot_id,
        'bot_state': bot_state,
        'delegation': delegation,
        'device_id': device_id,
        'lease_id': lease_id,
    }


async def test_renter_own_lease_payer_admits(squad_gate):
    with patch('hypermesh_service.squad_forum_gate.load_delegation', AsyncMock(return_value=squad_gate['delegation'])):
        async with squad_gate['maker']() as session:
            await session.execute(
                text("SELECT set_config('app.current_tenant_id', :tenant, true)"),
                {'tenant': str(squad_gate['tenant_id'])},
            )
            owner_sea = await require_squad_forum_admission(
                session,
                tenant_id=str(squad_gate['tenant_id']),
                owner_id=squad_gate['owner_id'],
                bot_id=squad_gate['bot_id'],
                forum_id=_FORUM,
                delegation_id=_DELEGATION_ID,
                agent_principal=_AGENT_SEA,
                owner_control=False,
                bot_state=squad_gate['bot_state'],
                device_id=str(squad_gate['device_id']),
            )
    assert owner_sea == _OWNER_SEA


async def test_mismatched_lease_payer_refused(squad_gate):
    async with squad_gate['maker']() as session, session.begin():
        await session.execute(
            text("SELECT set_config('app.current_tenant_id', :tenant, true)"),
            {'tenant': str(squad_gate['tenant_id'])},
        )
        await session.execute(
            text('UPDATE hypermesh_leases SET renter_user_id = :foreign WHERE id = :lease'),
            {'foreign': str(uuid4()), 'lease': str(squad_gate['lease_id'])},
        )

    with patch('hypermesh_service.squad_forum_gate.load_delegation', AsyncMock(return_value=squad_gate['delegation'])):
        async with squad_gate['maker']() as session:
            await session.execute(
                text("SELECT set_config('app.current_tenant_id', :tenant, true)"),
                {'tenant': str(squad_gate['tenant_id'])},
            )
            with pytest.raises(HTTPException) as refused:
                await require_squad_forum_admission(
                    session,
                    tenant_id=str(squad_gate['tenant_id']),
                    owner_id=squad_gate['owner_id'],
                    bot_id=squad_gate['bot_id'],
                    forum_id=_FORUM,
                    delegation_id=_DELEGATION_ID,
                    agent_principal=_AGENT_SEA,
                    owner_control=False,
                    bot_state=squad_gate['bot_state'],
                    device_id=str(squad_gate['device_id']),
                )
    assert refused.value.detail['code'] == 'squad_resource_owner_mismatch'