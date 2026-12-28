"""Durable bot rows; commit delivery before a task may leave the service."""
import json
import time
from contextlib import asynccontextmanager
from sqlalchemy import text
from controlplane_tenancy.db_session import get_session_maker
from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
from hypermesh_service import bot_assignment as policy


class BotStore:
    @asynccontextmanager
    async def transaction(self, tenant_id):
        async with get_session_maker()() as session:
            async with session.begin():
                await set_current_tenant_id_guc(session, tenant_id)
                yield session
        # The context has committed before callers receive a task or credential.

    async def create(self, state):
        async with self.transaction(state['tenant_id']) as session:
            await session.execute(text('''INSERT INTO visor_bots
                (tenant_id, bot_id, owner_id, state) VALUES
                (:tenant, :bot, :owner, CAST(:state AS jsonb))'''),
                dict(tenant=state['tenant_id'], bot=state['bot_id'],
                     owner=state['owner_id'], state=json.dumps(state)))
        return state

    @asynccontextmanager
    async def read_owned(self, tenant_id, owner_id, bot_id):
        """Keep the assignment stable through admission without persisting a transition."""
        async with self.transaction(tenant_id) as session:
            state = (await session.execute(text("""
                SELECT state FROM visor_bots
                WHERE tenant_id=:tenant AND owner_id=:owner AND bot_id=:bot FOR SHARE
            """), dict(tenant=tenant_id, owner=owner_id, bot=bot_id))).scalar_one_or_none()
            if state is None:
                raise policy.Refused('Bot is unavailable')
            policy.owner(state, tenant_id=tenant_id, owner_id=owner_id)
            if state['bot_id'] != bot_id:
                raise policy.Refused('Bot is unavailable')
            yield session, state

    async def change(self, tenant_id, bot_id, transition, *, authorize=None, forum_intent=None):
        async with self.transaction(tenant_id) as session:
            if forum_intent is not None:
                # Serialize identical forum intents across bots in this tenant.
                await session.execute(text(
                    'SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))'
                ), dict(scope=f'forum-intent:{tenant_id}:{forum_intent}'))
                conflict = (await session.execute(text("""SELECT 1 FROM visor_bots
                    WHERE tenant_id=:tenant AND bot_id<>:bot
                    AND state->'tasks' ? :task LIMIT 1"""),
                    dict(tenant=tenant_id, bot=bot_id, task=forum_intent))).scalar_one_or_none()
                if conflict is not None:
                    raise policy.Refused('Forum intent already bound')
            state = (await session.execute(text('''SELECT state FROM visor_bots
                WHERE tenant_id=:tenant AND bot_id=:bot FOR UPDATE'''),
                dict(tenant=tenant_id, bot=bot_id))).scalar_one_or_none()
            if state is None:
                raise policy.Refused('Bot is unavailable')
            if authorize is None:
                changed, output = transition(state)
            else:
                current = await authorize(session, state)
                changed, output = transition(state, current)
            await session.execute(text('''UPDATE visor_bots SET state=CAST(:state AS jsonb)
                WHERE tenant_id=:tenant AND bot_id=:bot'''),
                dict(tenant=tenant_id, bot=bot_id, state=json.dumps(changed)))
        return output

    async def recreate(self, tenant_id, bot_id, authorize, transition):
        async with self.transaction(tenant_id) as session:
            state = (await session.execute(text("""SELECT state FROM visor_bots
                WHERE tenant_id=:tenant AND bot_id=:bot FOR UPDATE"""),
                dict(tenant=tenant_id, bot=bot_id))).scalar_one_or_none()
            if state is None:
                raise policy.Refused('Bot is unavailable')
            auth = await authorize()
            changed, child, output = transition(state, auth)
            await session.execute(text("""INSERT INTO visor_bots
                (tenant_id, bot_id, owner_id, state) VALUES
                (:tenant, :bot, :owner, CAST(:state AS jsonb))"""),
                dict(tenant=tenant_id, bot=child['bot_id'], owner=child['owner_id'], state=json.dumps(child)))
            await session.execute(text("""UPDATE visor_bots SET state=CAST(:state AS jsonb)
                WHERE tenant_id=:tenant AND bot_id=:bot"""),
                dict(tenant=tenant_id, bot=bot_id, state=json.dumps(changed)))
        return output

    async def list_owned(self, tenant_id, owner_id, after=None):
        async with self.transaction(tenant_id) as session:
            states = (await session.execute(text('''SELECT state FROM visor_bots
                WHERE tenant_id=:tenant AND owner_id=:owner
                AND bot_id > CAST(:after AS uuid) ORDER BY bot_id LIMIT 101'''),
                dict(tenant=tenant_id, owner=owner_id, after=after or '00000000-0000-0000-0000-000000000000'))).scalars().all()
        now = time.time()
        return dict(bots=[policy.public_status(s, now=now) for s in states[:100]],
                    next_cursor=states[99]['bot_id'] if len(states) > 100 else None)
