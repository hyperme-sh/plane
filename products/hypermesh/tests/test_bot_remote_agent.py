from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

from fastapi import HTTPException, Request, Response

from hypermesh_service import bot_assignment as bots, bot_machine, bot_remote_agent as agents, client_machines
from hypermesh_service import bot_forum_routes, bot_remote_agent_routes as routes, bot_routes
from hypermesh_service.bot_remote_agent_routes import renter_model_lease, require_model_lease
from test_bot_machine import MachineOperationTests, uid


class RemoteAgentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        f = MachineOperationTests()
        f.setUp()
        self.f = f
        self.secret = 'hm_rag_' + 'a' * 64
        identity = {'device_id': uid(), 'enrollment_id': uid()}
        owner = {**f.auth, 'owner_sub': 'owner'}
        assignment = {'assignment_id': f.assignment, 'session_id': f.session}
        self.client = {**identity, 'secret': self.secret}
        self.enrolled = agents.enroll(f.state, **owner, **self.client, now=102)
        self.grant = {**owner, **identity, **assignment, 'expires_at': 110, 'now': 102}
        self.granted = agents.grant(self.enrolled, **self.grant, revoke=False)
        self.op = {**self.client, **assignment, 'task_id': f.task, 'operation_id': f.op,
                   'request_sha256': 'b' * 64, 'now': 102}

    def test_only_current_grant_can_consume_a_delivered_exact_operation(self):
        queued = deepcopy(self.granted)
        queued['tasks'][self.f.task]['status'] = 'queued'
        for state in (self.enrolled, queued, bots.control(
                self.granted, **self.f.auth, action='pause', now=102)):
            with self.assertRaises(bots.Refused):
                agents.operation(state, **self.op, command='begin')

        for field, wrong in (
            ('secret', 'hm_msi_' + 'a' * 64), ('request_sha256', 'c' * 64),
            ('enrollment_id', uid()), ('session_id', uid()),
        ):
            with self.subTest(field=field), self.assertRaises(bots.Refused):
                agents.operation(self.granted, **{**self.op, field: wrong}, command='begin')

        state, fact = agents.operation(self.granted, **self.op, command='begin')
        self.assertEqual(fact['device_id'], self.f.device)
        self.assertEqual(fact['caller_device_id'], self.client['device_id'])
        self.assertEqual(fact['expires_at'], 110)
        self.assertNotIn('remote_agent_clients', bots.public_status(state, now=102))
        with self.assertRaises(bots.Refused):
            agents.operation(state, **self.op, command='begin')

    def test_revoke_or_replace_grant_invalidates_active_operation(self):
        state, _ = agents.operation(self.granted, **self.op, command='begin')
        for updated in (agents.grant(state, **self.grant, revoke=True),
                        agents.grant(state, **self.grant, revoke=False)):
            with self.assertRaises(bots.Refused):
                agents.operation(updated, **self.op, command='check')
        with self.assertRaises(bots.Refused):
            agents.operation(state, **{**self.op, 'now': 110}, command='check')

    def test_protected_forum_operation_is_bound_to_one_lease(self):
        state = deepcopy(self.granted)
        binding = state['machine_binding'] | {'forum_id': 'forum-test', 'require_shared_model_lease': True}
        state['machine_binding'] = binding
        state['remote_agent_clients'][self.client['device_id']]['host'] = binding
        state['tasks'][self.f.task]['forum'] = {'id': 'forum-test', 'kind': 'remote-agent'}

        with self.assertRaises(bots.Refused):
            agents.operation(state, **self.op, command='begin')
        lease = uid()
        state, fact = agents.operation(state, **self.op, command='begin', model_lease_id=lease)
        self.assertEqual(fact['model_lease_id'], lease)
        for command in ('check', 'complete', 'cancel'):
            with self.assertRaises(bots.Refused):
                agents.operation(state, **self.op, command=command, model_lease_id=uid())
            _, fact = agents.operation(state, **self.op, command=command, model_lease_id=lease)
            self.assertEqual(fact['model_lease_id'], lease)


    def test_unattended_container_has_no_host_identity_and_requires_one_exact_lease(self):
        f = self.f
        state = bot_machine.bind_container({**f.state, 'mode': 'container', 'machine_binding': None},
            **f.auth, owner_sub='owner', forum_id='forum-test', now=102)
        state['tasks'][f.task]['forum'] = {'id': 'forum-test', 'kind': 'remote-agent'}
        state = agents.enroll(state, **f.auth, owner_sub='owner', **self.client, now=102)
        state = agents.grant(state, **self.grant, revoke=False)
        self.assertIsNone(state['machine_binding'])
        self.assertNotIn('container_binding', bots.public_status(state, now=102))
        with self.assertRaises(bots.Refused):
            agents.operation(state, **self.op, command='begin')
        lease = uid()
        state, fact = agents.operation(state, **self.op, command='begin', model_lease_id=lease)
        self.assertEqual(fact['model_lease_id'], lease)
        self.assertIsNone(fact['device_id'])
        for wrong in (None, uid()):
            with self.assertRaises(bots.Refused):
                agents.operation(state, **self.op, command='check', model_lease_id=wrong)
        agents.operation(state, **self.op, command='check', model_lease_id=lease)
        revoked = agents.grant(state, **self.grant, revoke=True)
        with self.assertRaises(bots.Refused):
            agents.operation(revoked, **self.op, command='check', model_lease_id=lease)

    def route_request(self):
        return Request({'type': 'http', 'headers': [
            (b'x-tenant-id', self.f.auth['tenant_id'].encode()),
            (b'authorization', f'Bearer {self.secret}'.encode()),
        ], 'app': SimpleNamespace(state=SimpleNamespace(hm_store=object()))})

    async def route_change(self, tenant, bot_id, transition, *, authorize):
        authority = await authorize('transaction', self.state)
        self.state, output = transition(self.state, authority)
        return output

    async def test_registered_host_protection_keeps_owner_model_grants(self):
        self.state = deepcopy(self.enrolled)
        host = self.state['machine_binding']
        host.update(forum_id='forum-test', require_shared_model_lease=True)
        self.state['remote_agent_clients'][self.client['device_id']]['host'] = host.copy()
        body = routes.RemoteGrant(version=1, **{key: self.grant[key] for key in (
            'device_id', 'enrollment_id', 'assignment_id', 'session_id', 'expires_at')})

        with (patch.object(client_machines, 'owner', AsyncMock(return_value=self.f.auth | {'owner_sub': 'owner'})),
              patch.object(bot_routes.store, 'change', side_effect=self.route_change),
              patch.object(bot_forum_routes, 'current_host', AsyncMock()) as current_host,
              patch.object(routes, 'renter_model_lease', AsyncMock()) as renter_lease,
              patch.object(routes.time, 'time', return_value=102)):
            for expires_at in (110, 112):
                result = await routes.grant(UUID(self.state['bot_id']), body.model_copy(update={'expires_at': expires_at}),
                                            self.route_request(), Response())
                self.assertFalse(result['revoked'])
                grant = self.state['remote_agent_clients'][self.client['device_id']]['grant']
                self.assertEqual(grant['expires_at'], expires_at)
                self.assertNotIn('squad', grant)
            self.assertEqual(current_host.await_count, 2)
            renter_lease.assert_not_awaited()

    async def test_renter_container_requires_scoped_grant_at_issue_and_use(self):
        f = self.f
        state = bot_machine.bind_container({**f.state, 'mode': 'container', 'machine_binding': None},
            **f.auth, owner_sub='owner', forum_id='forum-test', now=102)
        state['tasks'][f.task]['forum'] = {'id': 'forum-test', 'kind': 'remote-agent'}
        state = agents.enroll(state, **f.auth, owner_sub='owner', **self.client, now=102)
        self.state = agents.grant(state, **self.grant, revoke=False)
        request = self.route_request()
        bot_id = UUID(state['bot_id'])
        grant = routes.RemoteGrant(version=1, **{key: self.grant[key] for key in (
            'device_id', 'enrollment_id', 'assignment_id', 'session_id', 'expires_at')})
        operation = routes.RemoteOperation(version=1, request_id=uid(), command='begin',
            model_lease_id=uid(), **{key: self.op[key] for key in (
                'device_id', 'enrollment_id', 'assignment_id', 'session_id', 'task_id',
                'operation_id', 'request_sha256')})
        lease = SimpleNamespace(catalog_id='fixture-model', device_id=uid(), host_org_id=uid())

        with (patch.object(client_machines, 'owner', AsyncMock(return_value=f.auth | {'owner_sub': 'owner'})),
              patch.object(client_machines, 'current_owner', AsyncMock()),
              patch.object(bot_routes.store, 'change', side_effect=self.route_change),
              patch.object(routes, 'renter_model_lease', AsyncMock(return_value=lease)) as renter_lease,
              patch.object(routes, 'lease_deadline', AsyncMock(return_value=120)),
              patch.object(routes, 'require_project_slot', AsyncMock()) as project_slot,
              patch.object(routes.time, 'time', return_value=102)):
            for handler, body in ((routes.grant, grant), (routes.operation, operation)):
                with self.assertRaisesRegex(HTTPException, 'Sponsor model grant required'):
                    await handler(bot_id, body, request, Response())
            renter_lease.assert_not_awaited()

            squad = routes.SquadModelGrant(project_id='forum-test', model_lease_id=operation.model_lease_id,
                                           model_route=lease.catalog_id, max_runs=1)
            await routes.grant(bot_id, grant.model_copy(update={'squad': squad}), request, Response())
            scoped = operation.model_copy(update={'project_id': squad.project_id, 'model_route': squad.model_route})
            fact = await routes.operation(bot_id, scoped, request, Response())
            self.assertEqual(fact['project_id'], squad.project_id)
            self.assertEqual(fact['model_lease_id'], str(squad.model_lease_id))
            project_slot.assert_awaited_once_with('transaction', UUID(f.auth['tenant_id']), 'forum-test', f.op, 102)
            self.assertEqual(self.state['remote_agent_clients'][self.client['device_id']]['grant']['admitted_runs'], 1)


class ModelLeaseTests(unittest.IsolatedAsyncioTestCase):
    async def test_requires_exact_live_lease_and_reservation(self):
        tenant, owner, device, org, lease_id = (uid() for _ in range(5))
        lease = object()
        session = SimpleNamespace(scalar=AsyncMock(return_value=lease))
        authority = SimpleNamespace(covers=Mock(return_value=True), require_reservation=AsyncMock())
        args = (UUID(tenant), owner, {'device_id': device, 'organization_id': org}, UUID(lease_id))
        await require_model_lease(session, authority, *args)
        authority.require_reservation.assert_awaited_once_with(lease)
        query = session.scalar.await_args.args[0].compile()
        self.assertEqual(set(query.params.values()), {UUID(x) for x in (tenant, owner, device, org, lease_id)} | {'active', 0})
        self.assertIn('hypermesh_leases.close_requested_at IS NULL', str(query))
        self.assertIn('hypermesh_leases.failed_at IS NULL', str(query))
        self.assertIn('hypermesh_leases.self_use IS true', str(query))
        authority.require_reservation.reset_mock()
        for valid_lease, covered, status in ((False, True, 403), (True, False, 503)):
            session.scalar.return_value = lease if valid_lease else None
            authority.covers.return_value = covered
            with self.assertRaises(HTTPException) as refused:
                await require_model_lease(session, authority, *args)
            self.assertEqual(refused.exception.status_code, status)
        authority.require_reservation.assert_not_awaited()


    async def test_standard_container_lease_uses_discovered_host_and_owner_scope(self):
        tenant, owner, lease_id = (UUID(uid()) for _ in range(3))
        chosen = SimpleNamespace(device_id=UUID(uid()), host_org_id=UUID(uid()))
        session = SimpleNamespace(scalar=AsyncMock(return_value=chosen))
        store = object()
        with patch.object(client_machines, 'subject_banned', AsyncMock(return_value=False)) as banned, patch(
                'hypermesh_service.bot_remote_agent_routes.require_shared_reservation', new_callable=AsyncMock) as capacity:
            observed = await renter_model_lease(session, store, tenant, str(owner), lease_id, active=True)
            self.assertIs(observed, chosen)
            query = session.scalar.await_args.args[0].compile()
            self.assertEqual(set(query.params.values()), {tenant, owner, lease_id, 'p2_loaded_model', 'active'})
            self.assertIn('hypermesh_leases.close_requested_at IS NULL', str(query))
            banned.assert_awaited_once_with(session, tenant, devices=(chosen.device_id,))
            capacity.assert_awaited_once_with(store, chosen)
            banned.reset_mock()
            capacity.reset_mock()
            await renter_model_lease(session, store, tenant, str(owner), lease_id, active=False)
            self.assertNotIn('active', session.scalar.await_args.args[0].compile().params.values())
            capacity.assert_not_awaited()
            banned.assert_not_awaited()
            session.scalar.return_value = None
            with self.assertRaises(HTTPException) as rejected:
                await renter_model_lease(session, store, tenant, str(owner), lease_id, active=True)
            self.assertEqual(rejected.exception.status_code, 403)
