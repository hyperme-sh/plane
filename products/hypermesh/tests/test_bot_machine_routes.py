"""Machine route contracts with isolated owner and storage doubles."""
import asyncio
from copy import deepcopy
import json
import os
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from uuid import UUID
from fastapi import HTTPException, Request, Response
from hypermesh_service import client_machines, bot_routes as bots, bot_machine_routes as routes
from hypermesh_service import bot_forum_routes as forums
import test_bot_machine as fixtures


class MachineRouteTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture = fixtures.MachineOperationTests();fixture.setUp()
        self.fixture = fixture
        self.state = deepcopy(fixture.state)
        self.lock = asyncio.Lock()
        self.bound = {key:fixture.identity[key] for key in ('device_id','organization_id','owner_sub')}
        self.runtime = AsyncMock(return_value=UUID(fixture.device))
        self.registration = AsyncMock(return_value=self.bound)
        async def change(request, bot_id, transition):
            async with self.lock:
                if str(bot_id)!=self.state['bot_id'] or bots.tenant(request)!=self.state['tenant_id']:
                    raise HTTPException(403,'Bot unavailable')
                self.state,output = transition(self.state)
                return output
        self.patches=[patch.object(routes,'runtime_identity',self.runtime),
                      patch.object(routes,'registration',self.registration),
                      patch.object(routes.time,'time',return_value=102),
                      patch.object(bots,'change',change)]
        for p in self.patches:p.start()
        self.addCleanup(lambda:[p.stop() for p in reversed(self.patches)])
        self.body = routes.Operation(version=1,request_id=fixture.op,device_id=fixture.device,
            assignment_id=fixture.assignment,session_id=fixture.session,task_id=fixture.task,
            operation_id=fixture.op,request_sha256='b'*64,command='begin')
    def request(self,token='hm_msi_verified'):
        return Request({'type':'http','method':'POST','path':'/api/v1/hypermesh/bots/test/machine/operation','headers':[
            (b'authorization',('Bearer '+token).encode()),(b'x-tenant-id',self.fixture.auth['tenant_id'].encode())]})
    async def test_authenticates_machine_before_admission(self):
        response=Response()
        fact=await routes.operation(UUID(self.state['bot_id']),self.body,self.request(),response)
        self.assertEqual(fact['request_id'],self.fixture.op)
        self.assertEqual(fact['principal'],'owner')
        self.assertEqual(response.headers['cache-control'],'no-store')
        self.runtime.assert_awaited_once()
        self.registration.assert_awaited_once_with(self.fixture.auth['tenant_id'],UUID(self.fixture.device))

    async def test_container_binding_requires_configured_forum_and_current_host(self):
        state = {**self.state, 'mode': 'container', 'machine_binding': None}
        approved = {
            'tenant': self.fixture.auth['tenant_id'], 'owner': self.fixture.auth['owner_id'],
            'forum': 'fixture-forum',
        }
        body = forums.ContainerBinding(version=1, forum_id=approved['forum'], delegation_id='a' * 64,
            principal='A' * 43 + '.' + 'B' * 43, device_id=self.fixture.device)
        host = AsyncMock()

        async def change(tenant, bot, transition, *, authorize):
            await authorize('tx', state)
            updated, fact = transition(state, None)
            self.assertEqual(updated['machine_binding']['forum_id'], approved['forum'])
            return fact

        async def admission(session, **kwargs):
            if kwargs.get('forum_id') != approved['forum']:
                raise HTTPException(403, detail={'code': 'squad_delegation_wrong_forum'})
            return 'owner-sea'

        request = self.request('owner-session')
        with patch.object(bots, 'owner', AsyncMock(return_value=self.fixture.auth)), patch.object(
                bots, '_tenant_session_claims', return_value={'sub': 'owner'}), patch.object(
                forums, 'current_host', host), patch.object(bots.store, 'change', side_effect=change), patch.object(
                forums, 'require_squad_forum_admission', AsyncMock(side_effect=admission)):
            wrong = body.model_copy(update={'forum_id': 'another-forum'})
            with self.assertRaises(HTTPException) as refused:
                await forums.bind_container(UUID(state['bot_id']), wrong, request, Response())
            self.assertEqual(refused.exception.status_code, 403)
            host.assert_not_awaited()
            response = Response()
            fact = await forums.bind_container(UUID(state['bot_id']), body, request, response)
            self.assertEqual(fact, {'version': 1, 'forum_id': approved['forum'], 'device_id': self.fixture.device})
            self.assertEqual(response.headers['cache-control'], 'no-store')
            host.assert_awaited_once_with('tx', UUID(approved['tenant']), {**state, 'machine_binding': self.bound})
    async def test_unattended_renter_container_checks_configured_owner_without_host_lookup(self):
        state = {**self.state, 'mode': 'container', 'machine_binding': None}
        approved = {'tenant': self.fixture.auth['tenant_id'], 'owner': self.fixture.auth['owner_id'],
                    'forum': 'fixture-forum'}
        body = forums.ContainerBinding(version=1, forum_id=approved['forum'], delegation_id='a' * 64,
                                       principal='A' * 43 + '.' + 'B' * 43)
        current_state = None

        async def change(tenant, bot, transition, *, authorize):
            nonlocal current_state
            await authorize('tx', state)
            current_state, fact = transition(state, None)
            return fact

        request = self.request('owner-session')
        with patch.object(bots, 'owner', AsyncMock(return_value=self.fixture.auth)), patch.object(
                bots, '_tenant_session_claims', return_value={'sub': 'owner'}), patch.object(
                forums, 'current_host', AsyncMock()) as host, patch.object(
                client_machines, 'current_owner', AsyncMock()) as owner, patch.object(
                bots.store, 'change', side_effect=change), patch.object(
                forums, 'require_squad_forum_admission', AsyncMock(return_value='owner-sea')):
            fact = await forums.bind_container(UUID(state['bot_id']), body.model_copy(update={'device_id': None}),
                                              request, Response())
            self.assertEqual(fact, {'version': 1, 'forum_id': approved['forum']})
            self.assertEqual(current_state['container_binding'], {
                'renter_container': True, 'forum_id': approved['forum'], 'owner_sub': 'owner',
            })
            with self.assertRaises(HTTPException):
                await forums.current_execution('tx', UUID(approved['tenant']), current_state, forum_id='other')
            await forums.current_execution('tx', UUID(approved['tenant']), current_state, forum_id=approved['forum'])
            self.assertEqual(owner.await_count, 2)
            self.registration.assert_not_awaited()
            host.assert_not_awaited()

    async def test_renter_bootstrap_and_bot_credentials_refused(self):
        for token in ('renter','hm_dev_bootstrap','hm_bot_credential'):
            with self.assertRaises(HTTPException):await routes.operation(UUID(self.state['bot_id']),self.body,self.request(token),Response())
        self.runtime.assert_not_awaited()
        self.assertNotIn('machine_operations',self.state)
    async def test_owner_or_device_change_refuses_before_operation(self):
        self.registration.return_value={**self.bound,'owner_sub':'different-owner'}
        with self.assertRaises(ValueError):await routes.operation(UUID(self.state['bot_id']),self.body,self.request(),Response())
        self.assertNotIn('machine_operations',self.state)
        self.runtime.return_value=UUID(int=1)
        with self.assertRaises(HTTPException):await routes.operation(UUID(self.state['bot_id']),self.body,self.request(),Response())
    async def test_preview_does_not_begin_an_operation(self):
        context=routes.Context.model_validate(self.body.model_dump(include=set(routes.Context.model_fields)))
        fact=await routes.context(UUID(self.state['bot_id']),context,self.request(),Response())
        self.assertEqual(fact['session_id'],self.fixture.session)
        self.assertNotIn('machine_operations',self.state)
        self.assertNotIn('state',fact)

    async def test_editor_admission_requires_registered_owner_and_exact_digest(self):
        self.state['tasks']={}
        body=routes.OwnerPrompt.model_validate(self.body.model_dump(include=set(routes.OwnerPrompt.model_fields)))
        with patch.object(bots,'owner',AsyncMock(return_value=self.fixture.auth)), patch.object(bots,'_tenant_session_claims',return_value={'sub':'owner'}):
            fact=await routes.owner_prompt(UUID(self.state['bot_id']),body,self.request('owner-session'),Response())
        self.assertEqual(fact['request_sha256'],'b'*64)
        self.assertEqual(self.state['tasks'][self.fixture.task]['status'],'delivered')
        self.runtime.assert_not_awaited()
        self.state['tasks']={}
        with patch.object(bots,'owner',AsyncMock(return_value=self.fixture.auth)), patch.object(bots,'_tenant_session_claims',return_value={'sub':'another-owner'}):
            with self.assertRaises(HTTPException):
                await routes.owner_prompt(UUID(self.state['bot_id']),body,self.request('owner-session'),Response())
        self.assertEqual(self.state['tasks'],{})

    async def test_access_context_refuses_paused_assignment(self):
        body=routes.Context.model_validate(self.body.model_dump(include=set(routes.Context.model_fields)))
        fact=await routes.access_context(UUID(self.state['bot_id']),body,self.request(),Response())
        self.assertEqual(fact['device_id'],self.fixture.device)
        self.state['desired']='paused'
        with self.assertRaises(ValueError):
            await routes.access_context(UUID(self.state['bot_id']),body,self.request(),Response())

    async def test_access_context_binds_machine_and_nonce_without_mutating_state(self):
        body=routes.Context.model_validate(self.body.model_dump(include=set(routes.Context.model_fields)))
        before=deepcopy(self.state)
        response=Response()
        fact=await routes.access_context(UUID(self.state['bot_id']),body,self.request(),response)
        self.assertEqual(self.state,before)
        self.assertEqual(fact['request_id'],str(body.request_id))
        self.assertEqual(response.headers['cache-control'],'no-store')
        self.runtime.assert_awaited_once()
        self.registration.assert_awaited_once()
        for token in ('owner-session','hm_dev_bootstrap','hm_bot_credential'):
            with self.assertRaises(HTTPException):
                await routes.access_context(UUID(self.state['bot_id']),body,self.request(token),Response())
        self.registration.return_value={**self.bound,'organization_id':str(UUID(int=1))}
        with self.assertRaises(ValueError):
            await routes.access_context(UUID(self.state['bot_id']),body,self.request(),Response())

    async def test_coding_admission_and_claim_use_distinct_owner_and_machine_authority(self):
        import base64,json
        self.state['tasks']={}
        self.state['capabilities'].append('coding')
        f=self.fixture
        raw=base64.b64encode(json.dumps(dict(version=1,tenant_id=f.auth['tenant_id'],bot_id=self.state['bot_id'],
            device_id=f.device,assignment_id=f.assignment,session_id=f.session,task_id=f.task,
            operation_id=f.op,prompt='private',**{'class':'coding','destination':'owner-route','max_output_tokens':512})).encode()).decode()
        body=routes.CodingTask(version=1,request_id=f.op,device_id=f.device,assignment_id=f.assignment,
            session_id=f.session,task_id=f.task,workspace='/project',submission_base64=raw)
        with patch.object(bots,'owner',AsyncMock(return_value=f.auth)),patch.object(bots,'_tenant_session_claims',return_value={'sub':'owner'}):
            response=Response()
            result=await routes.coding_task(UUID(self.state['bot_id']),body,self.request('owner-session'),response)
            self.assertNotIn(raw,json.dumps(result))
            self.assertEqual(response.headers['cache-control'],'no-store')
        claim=routes.CodingClaim.model_validate(body.model_dump(include=set(routes.CodingClaim.model_fields)))
        with self.assertRaises(HTTPException):
            await routes.coding_claim(UUID(self.state['bot_id']),claim,self.request('hm_bot_secret'),Response())
        result=await routes.coding_claim(UUID(self.state['bot_id']),claim,self.request(),Response())
        self.assertEqual(result['task']['payload']['submission_base64'],raw)
        self.assertEqual(result['request_id'],str(claim.request_id))
        result=await routes.coding_claim(UUID(self.state['bot_id']),claim,self.request(),Response())
        self.assertIsNone(result['task'])
