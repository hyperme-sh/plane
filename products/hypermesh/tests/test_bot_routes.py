"""HTTP contracts against isolated state and identity doubles."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
import uuid

from fastapi import Request, HTTPException
from hypermesh_service import bot_routes as routes
from hypermesh_service import bot_assignment as policy
from hypermesh_service.bot_store import BotStore


def uid(): return str(uuid.uuid4())


def request(tenant, secret='owner-token'):
    return Request({'type': 'http', 'headers': [
        (b'x-tenant-id', tenant.encode()), (b'authorization', ('Bearer ' + secret).encode())]})


class MemoryStore:
    def __init__(self):
        self.rows = {}
        self.lock = asyncio.Lock()
    async def create(self, state):
        self.rows[state['bot_id']] = deepcopy(state)
    async def change(self, tenant, bot, transition):
        async with self.lock:
            state = self.rows.get(bot)
            if not state or state['tenant_id'] != tenant:
                raise policy.Refused('Bot is unavailable')
            updated, output = transition(deepcopy(state))
            self.rows[bot] = updated
            return output
    async def recreate(self, tenant, bot, authorize, transition):
        async with self.lock:
            state = self.rows.get(bot)
            if not state or state['tenant_id'] != tenant:
                raise policy.Refused('Bot is unavailable')
            auth = await authorize()
            parent, child, output = transition(deepcopy(state), auth)
            self.rows[bot] = parent
            self.rows[child['bot_id']] = child
            return output
    async def list_owned(self, tenant_id, owner_id, after=None):
        now = routes.time.time()
        return {'bots': [policy.public_status(s, now=now) for s in self.rows.values()
                         if s['tenant_id'] == tenant_id and s['owner_id'] == owner_id], 'next_cursor': None}


class BotRouteTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tenant, self.user, self.subject = uid(), uid(), 'verified-subject'
        self.request = request(self.tenant)
        self.store = MemoryStore()
        self.identity = AsyncMock(return_value=SimpleNamespace(user_id=self.user))
        self.patches = [patch.object(routes, 'store', self.store),
                        patch.object(routes, '_tenant_session_claims', return_value={
                            'tenant_id': self.tenant, 'sub': self.subject}),
                        patch.object(routes, 'identity_context', self.identity),
                        patch.object(routes.time, 'time', return_value=100)]
        for p in self.patches: p.start()
        self.addCleanup(lambda: [p.stop() for p in reversed(self.patches)])
        self.enrolled = await routes.enroll(routes.Enrollment(mode='interactive', platform='linux', capabilities=['desktop']), self.request)
        self.bot = uuid.UUID(self.enrolled['bot']['bot_id'])
        self.agent = request(self.tenant, self.enrolled['credential'])
        self.session, self.assignment, self.connection = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        await routes.assign(self.bot, routes.Assignment(assignment_id=self.assignment, session_id=self.session, expires_at=200), self.request)

    async def test_recreation_rechecks_owner_and_duplicate_never_issues_twice(self):
        self.store.rows[str(self.bot)]['mode'] = 'container'
        body = routes.Recreation(operation_id=uuid.uuid4(), action='clone', session_id=uuid.uuid4())
        outputs = await asyncio.gather(routes.recreate(self.bot, body, self.request),
                                       routes.recreate(self.bot, body, self.request), return_exceptions=True)
        self.assertEqual(sum(isinstance(v, dict) for v in outputs), 1)
        self.assertEqual(sum(isinstance(v, HTTPException) and v.status_code == 409 for v in outputs), 1)
        child = next(v for v in outputs if isinstance(v, dict))
        self.assertNotEqual(child['credential'], self.enrolled['credential'])
        self.assertEqual(child['bot']['desired'], 'paused')
        self.assertEqual(child['bot']['assignment']['session_id'], str(body.session_id))
        self.assertNotIn('credential_hash', child['bot'])
        self.identity.side_effect = [SimpleNamespace(user_id=self.user), SimpleNamespace(user_id=uid())]
        with self.assertRaises(HTTPException) as denied:
            await routes.recreate(self.bot, routes.Recreation(operation_id=uuid.uuid4(), action='clone', session_id=uuid.uuid4()), self.request)
        self.assertEqual(denied.exception.status_code, 403)
        self.assertEqual(len(self.store.rows), 2)

    async def test_enrollment_rechecks_current_identity_and_hides_digest(self):
        self.identity.assert_awaited_with('Bearer owner-token', uuid.UUID(self.tenant), self.subject)
        self.assertNotIn('credential_hash', self.enrolled['bot'])
        self.assertEqual(len(self.enrolled['credential']), 71)
        self.assertNotIn(self.enrolled['credential'], repr(self.store.rows))
        listed = await routes.list_bots(self.request)
        self.assertNotIn('credential', repr(listed))
        self.identity.side_effect = HTTPException(403, 'Membership revoked')
        with self.assertRaises(HTTPException) as error:
            await routes.control(self.bot, routes.Control(action='resume'), self.request)
        self.assertEqual(error.exception.status_code, 403)

    async def test_owner_session_and_tenant_are_mandatory(self):
        with patch.object(routes, '_tenant_session_claims', return_value=None):
            with self.assertRaises(HTTPException):
                await routes.list_bots(self.agent)
        with self.assertRaises(HTTPException):
            await routes.list_bots(request(uid()))
        self.identity.return_value = SimpleNamespace(user_id=uid())
        with self.assertRaises(HTTPException):
            await routes.control(self.bot, routes.Control(action='resume'), self.request)
        self.assertEqual((await routes.list_bots(self.request))['bots'], [])

    async def test_delivery_binding_duplicate_claim_and_cancellation(self):
        await routes.control(self.bot, routes.Control(action='resume'), self.request)
        beat = routes.Heartbeat(connection_id=self.connection, local_consent=True)
        await routes.heartbeat(self.bot, beat, self.agent)
        await routes.heartbeat(self.bot, beat, self.agent)
        task = routes.Task(task_id=uuid.uuid4(), assignment_id=self.assignment,
                           session_id=self.session, capability='desktop', payload={'action': 'view'})
        await routes.dispatch(self.bot, task, self.request)
        claims = await asyncio.gather(*[routes.claim(self.bot, routes.Claim(connection_id=self.connection), self.agent) for _ in range(2)])
        self.assertEqual(sum(c['task'] is not None for c in claims), 1)
        self.assertEqual(claims[0]['authorized_until'], 115)
        self.assertEqual(claims[0]['task']['session_id'], str(self.session))
        await routes.cancel(self.bot, task.task_id, self.request)
        status = await routes.heartbeat(self.bot, beat, self.agent)
        self.assertTrue(status['tasks'][0]['cancel_requested'])
        status = await routes.complete(self.bot, routes.Completion(connection_id=self.connection, task_id=task.task_id, status='cancelled'), self.agent)
        self.assertEqual(status['tasks'][0]['status'], 'cancelled')

    async def test_revoked_credential_and_other_tenant_cannot_poll(self):
        with self.assertRaises(HTTPException):
            await routes.heartbeat(self.bot, routes.Heartbeat(connection_id=self.connection, local_consent=True), request(uid(), self.enrolled['credential']))
        await routes.control(self.bot, routes.Control(action='revoke'), self.request)
        with self.assertRaises(HTTPException):
            await routes.claim(self.bot, routes.Claim(connection_id=self.connection), self.agent)

    async def test_clock_is_sampled_after_storage_lock(self):
        transition = routes.status_transition(policy.control, tenant_id=self.tenant, owner_id=self.user, action='resume')
        with patch.object(routes.time, 'time', return_value=201):
            with self.assertRaises(policy.Refused):
                transition(self.store.rows[str(self.bot)])


class TransactionTests(IsolatedAsyncioTestCase):
    async def test_listing_samples_time_after_rows_are_read(self):
        observed = []
        state = policy.enroll(bot_id=uid(), tenant_id=uid(), owner_id=uid(),
                              secret='hm_bot_' + 'c' * 64, mode='interactive',
                              platform='linux', capabilities=['desktop'], now=101)
        class Transaction:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
        class Session(Transaction):
            def begin(self): return Transaction()
            async def execute(self, sql, params):
                observed.append('select')
                return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [state]))
        def clock():
            self.assertEqual(observed, ['select'])
            return 102
        with patch('hypermesh_service.bot_store.get_session_maker', return_value=Session), patch('hypermesh_service.bot_store.set_current_tenant_id_guc', new=AsyncMock()), patch('hypermesh_service.bot_store.time.time', side_effect=clock):
            result = await BotStore().list_owned(state['tenant_id'], state['owner_id'])
        self.assertEqual(result['bots'][0]['bot_id'], state['bot_id'])

    async def test_commit_failure_never_returns_delivery(self):
        class Transaction:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): raise RuntimeError('commit failed')
        class Session:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            def begin(self): return Transaction()
            async def execute(self, sql, params):
                return SimpleNamespace(scalar_one_or_none=lambda: {'revision': 1})
        with patch('hypermesh_service.bot_store.get_session_maker', return_value=Session), patch('hypermesh_service.bot_store.set_current_tenant_id_guc', new=AsyncMock()):
            with self.assertRaisesRegex(RuntimeError, 'commit failed'):
                await BotStore().change(uid(), uid(), lambda s: (s, {'task': 'must not escape'}))
