"""Phone route contracts use isolated current-owner and credential authorities."""
from contextlib import asynccontextmanager
from copy import deepcopy
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from uuid import UUID
from fastapi import HTTPException, Request, Response
from hypermesh_service import bot_phone_routes as routes
from hypermesh_service import bot_routes as bots, client_machines as clients
import test_bot_phone as fixtures


class PhoneRouteTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        f = fixtures.PhoneGrantTests(); f.setUp(); self.f = f
        self.state = deepcopy(f.state)
        self.client = {**f.client, 'status': 'bound', 'authority_id': 'test', 'control_plane_id': 'test'}
        self.body = routes.Operation(version=1, request_id=f.f.op, device_id=f.client['device_id'],
            enrollment_id=f.client['request_id'], assignment_id=f.f.assignment,
            session_id=f.f.session, task_id=f.f.task, operation_id=f.f.op,
            request_sha256='b'*64, command='begin')
        self.request = Request({'type':'http','method':'POST','path':'/phone/operation',
            'client':('127.0.0.1',1234), 'headers':[(b'authorization',b'Bearer hm_msi_test'),
            (b'x-tenant-id',f.client['tenant_id'].encode())]})
        @asynccontextmanager
        async def transaction(*args): yield object()
        async def load(*args, **kwargs): return deepcopy(self.client)
        async def change(tenant, bot, transition, *, authorize):
            current = await authorize(object(), self.state)
            self.state, fact = transition(self.state, current)
            return fact
        self.authority = AsyncMock(return_value={'active':True})
        self.owner = AsyncMock()
        self.host = AsyncMock()
        self.patches = [patch.object(clients,'transaction',transaction),
            patch.object(clients,'load',load), patch.object(clients,'current_owner',self.owner),
            patch.object(clients,'authority',self.authority), patch.object(routes,'current_host',self.host),
            patch.object(bots.store,'change',change), patch.object(routes.time,'time',return_value=102)]
        for p in self.patches: p.start()
        self.addCleanup(lambda:[p.stop() for p in reversed(self.patches)])

    async def call(self):
        return await routes.operation(UUID(self.state['bot_id']),self.body,self.request,Response())

    async def test_credentials_are_introspected_and_never_returned(self):
        fact = await self.call()
        self.assertEqual(fact['caller_device_id'],self.client['device_id'])
        self.assertEqual(fact['device_id'],self.f.f.device)
        payload = self.authority.call_args.args[2]
        self.assertEqual(payload['request_id'],self.client['request_id'])
        self.assertEqual(len(payload['digest']),64)
        self.assertNotIn('hm_msi_',str(fact)+str(self.state)+str(payload))
        self.assertEqual(self.owner.await_count,2)

    async def test_inactive_credential_never_consumes_task(self):
        self.authority.return_value={'active':False}
        with self.assertRaises(HTTPException): await self.call()
        self.assertNotIn('machine_operations',self.state)

    async def test_revocation_during_introspection_wins(self):
        async def revoke(*args,**kwargs):
            self.client['status']='revoked'
            return {'active':True}
        self.authority.side_effect=revoke
        with self.assertRaises(HTTPException): await self.call()
        self.assertNotIn('machine_operations',self.state)

    async def test_owner_authority_checked_again_before_admission(self):
        self.owner.side_effect=[None,HTTPException(403,'Owner removed')]
        with self.assertRaises(HTTPException): await self.call()
        self.assertNotIn('machine_operations',self.state)

    async def test_wrong_enrollment_refused_before_introspection(self):
        self.client['request_id']=fixtures.uid()
        with self.assertRaises(HTTPException): await self.call()
        self.authority.assert_not_awaited()

    async def test_host_ban_or_retirement_prevents_admission_and_renewal(self):
        for command in ('begin', 'check'):
            self.body.command = command
            self.host.side_effect = HTTPException(403, 'Execution host unavailable')
            with self.assertRaises(HTTPException): await self.call()
        self.assertNotIn('machine_operations', self.state)

    async def test_owner_admission_checks_owner_and_current_host(self):
        self.state['tasks'] = {}
        body = routes.OwnerPrompt(**self.body.model_dump(exclude={'operation_id', 'command'}))
        who = {k:self.client[k] for k in ('tenant_id','owner_id','owner_sub')}
        with patch.object(clients, 'owner', AsyncMock(return_value=who)):
            result = await routes.owner_prompt(UUID(self.state['bot_id']), body, self.request, Response())
        self.assertEqual(result['request_id'], str(body.request_id))
        self.assertEqual(self.state['tasks'][str(body.task_id)]['status'], 'delivered')
        self.host.assert_awaited_once()
        self.authority.assert_not_awaited()

    async def test_owner_admission_refuses_other_owner_or_revoked_phone(self):
        body = routes.OwnerPrompt(**self.body.model_dump(exclude={'operation_id', 'command'}))
        who = {k:self.client[k] for k in ('tenant_id','owner_id','owner_sub')}
        self.state['tasks'] = {}
        for changed in ({'owner_id': fixtures.uid()}, {'owner_sub': 'other'}):
            with patch.object(clients, 'owner', AsyncMock(return_value={**who, **changed})):
                with self.assertRaises(HTTPException):
                    await routes.owner_prompt(UUID(self.state['bot_id']), body, self.request, Response())
        self.client['status'] = 'revoked'
        with patch.object(clients, 'owner', AsyncMock(return_value=who)):
            with self.assertRaises(HTTPException):
                await routes.owner_prompt(UUID(self.state['bot_id']), body, self.request, Response())
        self.assertEqual(self.state['tasks'], {})
