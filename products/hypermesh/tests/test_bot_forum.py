import unittest
from collections import deque
from unittest.mock import AsyncMock, patch
from uuid import UUID

from fastapi import FastAPI, HTTPException, Response
from httpx import ASGITransport, AsyncClient
from hypermesh_service import bot_assignment as bots, bot_forum as forum, bot_machine as machine
from hypermesh_service import bot_forum_routes as routes, bot_routes
from hypermesh_service.squad_sociacl import lp_encode
from test_bot_machine import MachineOperationTests, uid
from test_squad_bot_binding import _sea_keypair, _sign


class PublicationCapacityTests(unittest.TestCase):
    def test_worker_budget_expires_at_the_window_boundary(self):
        with patch.object(routes, '_publication_attempts', deque()), \
             patch.object(routes, '_PUBLICATIONS_PER_SECOND', 1), \
             patch.object(routes.time, 'monotonic', side_effect=[10, 10.5, 11]):
            routes.reserve_publication_verification('source-a')
            with self.assertRaises(HTTPException) as error:
                routes.reserve_publication_verification('source-a')
            self.assertEqual(error.exception.status_code, 429)
            self.assertEqual(error.exception.headers['Retry-After'], '1')
            routes.reserve_publication_verification('source-a')

    def test_one_peer_cannot_use_the_entire_worker_budget(self):
        with patch.object(routes, '_publication_attempts', deque()), \
             patch.object(routes, '_PUBLICATIONS_PER_SOURCE', 1), \
             patch.object(routes.time, 'monotonic', return_value=42):
            routes.reserve_publication_verification('source-a')
            with self.assertRaises(HTTPException):
                routes.reserve_publication_verification('source-a')
            routes.reserve_publication_verification('source-b')


class ForumIntentTests(unittest.TestCase):
    def setUp(self):
        f = MachineOperationTests()
        f.setUp()
        self.f = f
        self.state = {**f.state, 'tasks': {}}
        self.scope = dict(forum_id='forum-fixture', source_task_id=uid(),
                          assignment_id=f.assignment, session_id=f.session)
        self.task = forum.intent_id(f.auth['tenant_id'], self.scope['forum_id'],
                                    self.scope['source_task_id'])
        self.intent = dict(**self.scope, **f.auth, task_id=self.task,
                           principal='fixture', kind='remote-agent', request_sha256='b' * 64)

    def test_matching_retry_keeps_one_task_and_rejects_conflicts(self):
        state, fact = forum.admit(self.state, **self.intent, now=102)
        retry, again = forum.admit(state, **self.intent, now=103)
        self.assertEqual(state, retry)
        self.assertEqual(fact, again)
        self.assertEqual(fact['status'], 'queued')
        for key, value in [('request_sha256', 'c' * 64), ('principal', 'other'),
                           ('owner_id', uid()), ('session_id', uid())]:
            with self.subTest(key=key), self.assertRaises(bots.Refused):
                forum.admit(state, **{**self.intent, key: value}, now=103)

    def test_remote_operation_depends_on_visors_claim_and_current_pause(self):
        state, _ = forum.admit(self.state, **self.intent, now=102)
        args = {**self.f.args, 'task_id': self.task, 'actor': {'audience': 'remote-agent'}}
        with self.assertRaises(bots.Refused):
            machine.operation(state, **args, command='begin')
        state, prior_client = bots.claim(state, secret=self.f.secret,
                                         connection_id=self.f.connection, now=102)
        self.assertIsNone(prior_client)
        state, task = bots.claim(state, secret=self.f.secret,
                                 connection_id=self.f.connection, now=102, forum_prompt=True)
        self.assertEqual(task['forum']['kind'], 'remote-agent')
        with self.assertRaises(bots.Refused):
            machine.operation(state, **{**args, 'actor': None}, command='begin')
        state, _ = machine.operation(state, **args, command='begin')
        state, fact = forum.control(state, **self.scope, **self.f.auth, task_id=self.task,
                                    action='pause', now=103)
        self.assertEqual(fact['desired'], 'paused')
        with self.assertRaises(bots.Refused):
            machine.operation(state, **{**args, 'now': 103}, command='check')

    def test_container_binding_grants_only_its_remote_forum_prompt(self):
        f = self.f
        state = bots.enroll(bot_id=uid(), **f.auth, secret=f.secret, mode='container',
                            platform='linux', capabilities=['prompt'], now=100)
        host = dict(device_id=f.device, organization_id=f.org, owner_sub='owner')
        with self.assertRaises(machine.Refused):
            machine.bind(state, **f.auth, **host, now=100)
        state = machine.bind(state, **f.auth, **host, forum_id=self.scope['forum_id'], now=100)
        with self.assertRaises(machine.Refused):
            machine.bind(state, **f.auth, **host, forum_id='another-forum', now=100)
        state = bots.assign(state, **f.auth, session_id=f.session, assignment_id=f.assignment,
                            expires_at=500, now=100)
        state = bots.control(state, **f.auth, action='resume', now=100)
        for now in (100, 101):
            state = bots.heartbeat(state, secret=f.secret, connection_id=f.connection,
                                   local_consent=True, now=now)
        with self.assertRaises(machine.Refused):
            machine.context(state, **f.identity, now=102)
        for changes in ({'forum_id': 'another-forum'}, {'kind': 'local'}):
            with self.subTest(changes=changes), self.assertRaises(bots.Refused):
                forum.admit(state, **(self.intent | changes), now=102)

        state, _ = forum.admit(state, **self.intent, now=102)
        state, delivered = bots.claim(state, secret=f.secret, connection_id=f.connection,
                                      forum_prompt=True, now=102)
        self.assertEqual(delivered['forum']['id'], self.scope['forum_id'])
        remote = f.args | {
            'identity': f.identity | {'forum_id': self.scope['forum_id']},
            'task_id': self.task, 'actor': {'audience': 'remote-agent'},
        }
        for changed in (remote | {'actor': None}, remote | {'identity': f.identity}):
            with self.assertRaises(machine.Refused):
                machine.operation(state, **changed, command='begin')
        ordinary = {**state, 'tasks': {self.task: {
            key: value for key, value in state['tasks'][self.task].items() if key != 'forum'}}}
        with self.assertRaises(machine.Refused):
            machine.operation(ordinary, **remote, command='begin')
        active, fact = machine.operation(state, **remote, command='begin')
        self.assertEqual(fact['state'], 'active')
        paused = bots.control(active, **f.auth, action='pause', now=103)
        with self.assertRaises(machine.Refused):
            machine.operation(paused, **(remote | {'now': 103}), command='check')

    def test_forum_pause_is_assignment_bound(self):
        state, _ = forum.admit(self.state, **self.intent, now=102)
        control = dict(**self.scope, **self.f.auth, task_id=self.task, action='pause', now=103)
        for key, value in [('forum_id', 'different'), ('session_id', uid()), ('owner_id', uid())]:
            with self.subTest(key=key), self.assertRaises(bots.Refused):
                forum.control(state, **{**control, key: value})


    def test_posting_fence_uses_delivered_identity_and_current_run_control(self):
        state, _ = forum.admit(self.state, **self.intent, now=102)
        proof = dict(task_id=self.task, assignment_id=self.scope['assignment_id'],
                     session_id=self.scope['session_id'], delivery_id=uid(),
                     forum_id=self.scope['forum_id'], principal=self.intent['principal'], now=103)
        with self.assertRaises(bots.Refused):
            forum.publishable(state, **proof)
        state, task = bots.claim(state, secret=self.f.secret,
                                 connection_id=self.f.connection, now=102, forum_prompt=True)
        proof['delivery_id'] = task['delivery_id']
        self.assertEqual(forum.publishable(state, **proof)['status'], 'delivered')
        paused = bots.control(state, **self.f.auth, action='pause', now=103)
        with self.assertRaises(bots.Refused):
            forum.publishable(paused, **proof)
        for key, value in [('principal', 'different'), ('delivery_id', uid()),
                           ('session_id', uid()), ('now', 117)]:
            with self.subTest(key=key), self.assertRaises(bots.Refused):
                forum.publishable(state, **{**proof, key: value})

    def test_terminal_publication_is_durable_exact_and_ordered_with_pause(self):
        state, _ = forum.admit(self.state, **self.intent, now=102)
        state, task = bots.claim(state, secret=self.f.secret,
                                 connection_id=self.f.connection, now=102, forum_prompt=True)
        proof = dict(task_id=self.task, assignment_id=self.scope['assignment_id'],
                     session_id=self.scope['session_id'], delivery_id=task['delivery_id'],
                     forum_id=self.scope['forum_id'], principal=self.intent['principal'],
                     sequence=1, status='completed', digest='a' * 64, now=103)
        with self.assertRaises(bots.Refused):
            forum.authorize_publication(state, **proof)
        state['tasks'][self.task]['status'] = 'completed'
        with self.assertRaises(bots.Refused):
            forum.authorize_publication(state, **{**proof, 'status': 'failed'})
        accepted = forum.authorize_publication(state, **proof)
        self.assertEqual(forum.authorize_publication(accepted, **proof), accepted)
        with self.assertRaises(bots.Refused):
            forum.authorize_publication(accepted, **{**proof, 'digest': 'b' * 64})
        paused = bots.control(accepted, **self.f.auth, action='pause', now=103)
        with self.assertRaises(bots.Refused):
            forum.authorize_publication(paused, **proof)

    def test_artifact_publication_uses_the_original_delegation_and_current_delivery(self):
        agent_grant = 'a' * 64
        intent = {**self.intent, 'delegation_id': agent_grant}
        state, _ = forum.admit(self.state, **intent, now=102)
        for alternate in (None, 'b' * 64):
            with self.assertRaises(bots.Refused):
                forum.admit(state, **{**intent, 'delegation_id': alternate}, now=103)
        state, task = bots.claim(state, secret=self.f.secret, connection_id=self.f.connection,
                                 now=102, forum_prompt=True)
        submission = dict(task_id=self.task, assignment_id=self.scope['assignment_id'],
                          session_id=self.scope['session_id'], delivery_id=task['delivery_id'],
                          forum_id=self.scope['forum_id'], principal=self.intent['principal'],
                          delegation_id=agent_grant, artifact_kind='brief', digest='c' * 64, now=103)
        with self.assertRaises(bots.Refused):
            forum.authorize_artifact_publication(state, **submission)
        state['tasks'][self.task]['status'] = 'completed'
        accepted = forum.authorize_artifact_publication(state, **submission)
        self.assertIs(forum.authorize_artifact_publication(accepted, **submission), accepted)
        result = bots.public_status(accepted, now=103)['tasks'][0]
        self.assertNotIn('artifact_publications', result)
        self.assertNotIn('forum_delegation_id', result)

        for field, wrong in [('digest', 'd' * 64), ('delegation_id', 'b' * 64), ('delivery_id', uid()),
                             ('assignment_id', uid()), ('session_id', uid()), ('forum_id', 'other-forum'),
                             ('principal', 'other-agent')]:
            with self.subTest(field=field), self.assertRaises(bots.Refused):
                forum.authorize_artifact_publication(accepted, **{**submission, field: wrong})

        cancelled = bots.cancel(accepted, **self.f.auth, task_id=self.task, now=103)
        reassigned = bots.assign(accepted, **self.f.auth, session_id=uid(), assignment_id=uid(),
                                 expires_at=500, now=103)
        disallowed = [
            cancelled,
            reassigned,
            {**accepted, 'local_consent': False},
            {**accepted, 'tasks': {self.task: {**accepted['tasks'][self.task], 'editor_deadline': 103}}},
        ]
        for changed in disallowed:
            with self.assertRaises(bots.Refused):
                forum.authorize_artifact_publication(changed, **submission)

    def test_delegated_control_uses_only_the_current_forum_assignment(self):
        state, _ = forum.admit(self.state, **self.intent, now=102)
        request = dict(**self.f.auth, forum_id=self.scope['forum_id'],
                       principal=self.intent['principal'], action='pause', now=103)
        paused, fact = forum.control_current(state, **request)
        self.assertEqual(fact['desired'], 'paused')
        self.assertEqual(paused['desired'], 'paused')
        for key, wrong in [('forum_id', 'other'), ('owner_id', uid()), ('principal', 'other')]:
            with self.assertRaises(bots.Refused):
                forum.control_current(state, **{**request, key: wrong})


class ForumRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_signed_publications_are_admitted_and_retried_per_artifact_kind(self):
        import json
        from pathlib import Path

        path = Path(__file__).parent / 'fixtures' / 'squad-task-status.json'
        self.contract = json.loads(path.read_text())
        fixture = ForumIntentTests()
        fixture.setUp()
        f = fixture.f
        tenant = f.auth['tenant_id']
        bot = fixture.state['bot_id']
        key, principal = _sea_keypair()
        delegation = 'a' * 64
        state, _ = forum.admit(fixture.state, **{**fixture.intent, 'principal': principal,
                                                'delegation_id': delegation}, now=102)
        state, task = bots.claim(state, secret=f.secret, connection_id=f.connection, now=102, forum_prompt=True)
        state['tasks'][fixture.task]['status'] = 'completed'
        url = f'/{bot}/forum/publications'
        headers = {'X-Tenant-ID': tenant}

        def payload(kind, digest):
            scope = dict(forum_id=fixture.scope['forum_id'], task_id=fixture.task, assignment_id=f.assignment,
                         session_id=f.session, delivery_id=task['delivery_id'], delegation_id=delegation,
                         principal=principal, artifact_kind=kind, digest=digest)
            message = lp_encode(['squad-plane-artifact-publication-v1', tenant, bot, *scope.values()])
            return dict(version=1, **scope, signature=_sign(key, message))

        async def change(tenant_id, bot_id, transition, *, authorize):
            nonlocal state
            self.assertEqual((tenant_id, bot_id), (tenant, bot))
            authority = await authorize('transaction', state)
            state, result = transition(state, authority)
            return result

        app = FastAPI()
        app.include_router(routes.router)
        async with AsyncClient(transport=ASGITransport(app=app), base_url='https://plane.example') as client:
            with (patch.object(bot_routes.store, 'change', side_effect=change) as store,
                  patch.object(routes, 'current_execution', AsyncMock()),
                  patch.object(routes, 'require_squad_forum_admission', AsyncMock()) as authorize,
                  patch.object(routes.time, 'time', return_value=103)):
                brief = payload('brief', 'b' * 64)
                forged = await client.post(url, headers=headers, json={**brief, 'digest': 'f' * 64})
                self.assertEqual(forged.status_code, 403)
                foreign = await client.post(url, headers={'X-Tenant-ID': uid()}, json=brief)
                self.assertEqual(foreign.status_code, 403)
                store.assert_not_called()

                for kind, digest in [('brief', 'b' * 64), ('workbook', 'c' * 64), ('preview', 'd' * 64)]:
                    result = await client.post(url, headers=headers, json=payload(kind, digest))
                    self.assertEqual(result.status_code, 200, result.text)
                    self.assertEqual(result.json(), {'version': 1, 'digest': digest})
                    self.assertEqual(result.headers['cache-control'], 'no-store')
                    self.assertEqual(authorize.await_args.kwargs['delegation_id'], delegation)
                    self.assertEqual(authorize.await_args.kwargs['agent_principal'], principal)
                    self.assertTrue(authorize.await_args.kwargs['recheck_expiry'])
                    self.assertFalse(authorize.await_args.kwargs['owner_control'])

                revision = state['revision']
                retry = await client.post(url, headers=headers, json=payload('brief', 'b' * 64))
                self.assertEqual(retry.status_code, 200)
                self.assertEqual(state['revision'], revision)
                conflict = await client.post(url, headers=headers, json=payload('brief', 'f' * 64))
                self.assertEqual(conflict.status_code, 409)
                authorize.side_effect = HTTPException(403, 'Delegation revoked')
                revoked = await client.post(url, headers=headers, json=brief)
                self.assertEqual(revoked.status_code, 403)
                self.assertEqual(state['revision'], revision)

    async def test_delegation_admits_and_controls_the_exact_task(self):
        fixture = MachineOperationTests()
        fixture.setUp()
        state = {**fixture.state, 'tasks': {}}
        bot_id = UUID(state['bot_id'])
        scope = dict(version=1, forum_id='forum-fixture', delegation_id='a' * 64,
                     source_task_id=uid(), assignment_id=fixture.assignment, session_id=fixture.session)
        first = routes.RemoteTask(**scope, principal='A' * 64 + '.' + 'B' * 64,
                                  kind='remote-agent', request_sha256='b' * 64)
        scope = {**scope, 'source_task_id': uid(), 'delegation_id': 'c' * 64}
        second = routes.RemoteTask(**scope, principal='C' * 64 + '.' + 'D' * 64,
                                   kind='remote-agent', request_sha256='d' * 64)

        async def change(tenant, bot, transition, *, authorize, forum_intent=None):
            nonlocal state
            authority = await authorize('transaction', state)
            state, result = transition(state, authority)
            return result

        with (patch.object(bot_routes, 'owner', AsyncMock(return_value=fixture.auth)),
              patch.object(bot_routes.store, 'change', side_effect=change),
              patch.object(routes, 'current_execution', AsyncMock()),
              patch.object(routes, 'require_squad_forum_admission', AsyncMock()) as admit,
              patch.object(routes.time, 'time', return_value=102)):
            await routes.task(bot_id, first, None, Response())
            accepted = await routes.task(bot_id, second, None, Response())
            self.assertEqual(accepted['status'], 'queued')
            self.assertEqual(admit.await_args.kwargs['delegation_id'], second.delegation_id)

            for action in (None, 'pause', 'resume'):
                confirmed = await routes.control(bot_id, routes.Control(**scope, action=action), None, Response())
                self.assertEqual(confirmed['task_id'], accepted['task_id'])
                self.assertEqual(confirmed['desired'], 'paused' if action == 'pause' else 'running')
                self.assertEqual(admit.await_args.kwargs['agent_principal'], second.principal)
                self.assertEqual(admit.await_args.kwargs['delegation_id'], second.delegation_id)
                self.assertEqual(admit.await_args.kwargs['owner_control'], action is not None)

            admit.reset_mock()
            for field in ('source_task_id', 'assignment_id', 'session_id'):
                wrong_scope = routes.Control(**{**scope, field: uid()})
                with self.subTest(field=field), self.assertRaises(HTTPException) as refused:
                    await routes.control(bot_id, wrong_scope, None, Response())
                self.assertEqual(refused.exception.status_code, 403)
            admit.assert_not_awaited()


class WorkerGrantFixture:
    def __init__(self):
        import base64
        import json

        fixture = MachineOperationTests()
        fixture.setUp()
        self.f = fixture
        self.state = {**fixture.state, 'tasks': {}, 'capabilities': ['coding']}
        self.project = 'fixture-project'
        self.source_task_id = uid()
        self.task_id = forum.intent_id(fixture.auth['tenant_id'], self.project, self.source_task_id)
        body = dict(
            version=1, tenant_id=fixture.auth['tenant_id'], device_id=fixture.device,
            bot_id=self.state['bot_id'], assignment_id=fixture.assignment,
            session_id=fixture.session, task_id=self.task_id, operation_id=uid(),
            prompt='Prepare a scoped change', destination='fixture-model', max_output_tokens=128,
            **{'class': 'coding'},
        )
        self.coding = dict(
            repository='fixture/repo', issue_number=7, base_commit='a' * 40,
            actions=['checkout', 'push_branch', 'read_ci'],
            allowed_destinations=['https://github.com', 'https://api.github.com'],
            max_output_tokens=128,
        )
        self.browser = dict(
            browser_session_id=uid(), allowed_origins=['https://127.0.0.1:8443'],
            actions=['navigate', 'read_text'],
        )
        self.scope = dict(
            grant_id=uid(), expires_at_ms=113000, coding=self.coding, browser=self.browser,
        )
        self.request = dict(
            forum_id=self.project, source_task_id=self.source_task_id, delegation_id='d' * 64,
            assignment_id=fixture.assignment, session_id=fixture.session,
            principal='a' * 64 + '.' + 'b' * 64, kind='local', workspace='/fixture',
            submission_base64=base64.b64encode(json.dumps(body).encode()).decode(),
            worker_grant=self.scope,
        )

    def admit(self, state=None, **changes):
        return forum.admit(
            state if state is not None else self.state, **self.f.auth,
            task_id=self.task_id, now=102, **(self.request | changes),
        )

    def claim(self, state, **changes):
        from hypermesh_service import bot_coding

        args = dict(task_id=self.task_id, worker_generation=1, project='/fixture',
                    identity=self.f.identity, now=103)
        return bot_coding.claim(state, **(args | changes))

    def check_args(self, delivery):
        return dict(identity=self.f.identity, project_id=self.project, task_id=self.task_id,
                    grant_id=self.scope['grant_id'], delivery_id=delivery['delivery_id'],
                    worker_generation=1, now=103)


class WorkerGrantTests(unittest.TestCase):
    def setUp(self):
        self.fixture = WorkerGrantFixture()

    def test_private_delivery_and_retry_use_the_exact_scope(self):
        from hypermesh_service import bot_worker_grants as grants

        f = self.fixture
        queued, status = f.admit()
        self.assertEqual(status['worker_grant_id'], f.scope['grant_id'])
        self.assertEqual(status['worker_generation'], 1)
        self.assertEqual(f.admit(queued), (queued, status))
        for change in (
            {'worker_grant': None},
            {'worker_grant': f.scope | {'grant_id': uid()}},
            {'worker_grant': f.scope | {'coding': f.coding | {'repository': 'fixture/other'}}},
            {'delegation_id': 'e' * 64},
        ):
            with self.subTest(change=change), self.assertRaises(bots.Refused):
                f.admit(queued, **change)
        for change in ({'task_id': None}, {'worker_generation': None}, {'worker_generation': 2}):
            with self.subTest(change=change):
                self.assertIsNone(f.claim(queued, **change)[1]['task'])
        delivered, result = f.claim(queued)
        delivery = result['task']
        self.assertNotIn('worker_grant', delivery)
        self.assertNotIn('worker_grant', bots.public_status(delivered, now=103)['tasks'][0])
        self.assertIsNone(f.claim(delivered)[1]['task'])
        _, fact = grants.current(delivered, **f.check_args(delivery))
        self.assertEqual(fact['grant'], f.scope)
        self.assertEqual(fact['project_id'], f.project)
        self.assertEqual(fact['expires_at_ms'], 113000)
        for field, wrong in (
            ('project_id', 'other'), ('task_id', uid()), ('grant_id', uid()),
            ('delivery_id', uid()), ('worker_generation', 2),
            ('identity', f.f.identity | {'device_id': uid()}),
        ):
            with self.subTest(field=field), self.assertRaises(bots.Refused):
                grants.current(delivered, **(f.check_args(delivery) | {field: wrong}))

    def test_pause_stop_revocation_expiry_and_worker_replacement_cut_access(self):
        from hypermesh_service import bot_worker_grants as grants

        f = self.fixture
        queued, _ = f.admit()
        delivered, result = f.claim(queued)
        args = f.check_args(result['task'])
        revoked = grants.revoke(delivered, **f.f.auth,
                                task_id=f.task_id, grant_id=f.scope['grant_id'], now=103)
        self.assertIs(grants.revoke(revoked, **f.f.auth, task_id=f.task_id,
                                   grant_id=f.scope['grant_id'], now=104), revoked)
        with self.assertRaises(bots.Refused):
            f.admit(revoked)
        for changed in (
            revoked,
            bots.cancel(delivered, **f.f.auth, task_id=f.task_id, now=103),
            bots.heartbeat(delivered, secret=f.f.secret, connection_id=uid(),
                           local_consent=True, now=103),
            *(bots.control(delivered, **f.f.auth, action=action, now=103)
              for action in ('pause', 'stop', 'revoke')),
        ):
            with self.assertRaises(bots.Refused):
                grants.current(changed, **args)
        with self.assertRaises(bots.Refused):
            grants.current(delivered, **(args | {'now': 113}))
        stopped = bots.control(delivered, **f.f.auth, action='stop', now=103)
        replacement = bots.assign(stopped, **f.f.auth, session_id=uid(), assignment_id=uid(),
                                  expires_at=500, now=103)
        with self.assertRaises(bots.Refused):
            grants.current(replacement, **args)

    def test_model_completion_leaves_scope_until_worker_finish(self):
        from hypermesh_service import bot_worker_grants as grants

        f = self.fixture
        queued, _ = f.admit()
        delivered, result = f.claim(queued)
        delivery = result['task']
        args = f.check_args(delivery)
        operation = dict(
            identity=f.f.identity, task_id=f.task_id, now=103,
            operation_id=delivery['payload']['operation_id'],
            request_sha256=delivery['payload']['request_sha256'],
        )
        started, _ = machine.operation(delivered, **operation, command='begin')
        task, fact = grants.current(started, **args, finishing=True)
        with self.assertRaises(bots.Refused):
            grants.finish(started, task=task, fact=fact, now=103)
        completed, _ = machine.operation(started, **operation, command='complete')
        task, fact = grants.current(completed, **args, finishing=True)
        self.assertEqual(fact['state'], 'active')
        ended, result = grants.finish(completed, task=task, fact=fact, now=103)
        self.assertEqual(result['state'], 'completed')
        with self.assertRaises(bots.Refused):
            grants.current(ended, **args)
        task, fact = grants.current(ended, **args, finishing=True)
        self.assertEqual(grants.finish(ended, task=task, fact=fact, now=103), (ended, result))

        publish = dict(task_id=f.task_id, assignment_id=f.f.assignment, session_id=f.f.session,
                       delivery_id=delivery['delivery_id'], forum_id=f.project, principal=f.request['principal'],
                       delegation_id=f.request['delegation_id'], artifact_kind='brief', digest='b' * 64, now=103)
        forum.authorize_artifact_publication(ended, **publish)
        revoked = grants.revoke(ended, **f.f.auth, task_id=f.task_id, grant_id=f.scope['grant_id'], now=103)
        with self.assertRaises(bots.Refused):
            forum.authorize_artifact_publication(revoked, **publish)

    def test_budget_and_deadline_bound_owner_admission(self):
        f = self.fixture
        for scope in (f.scope | {'expires_at_ms': 501000},
                      f.scope | {'coding': f.coding | {'max_output_tokens': 127}}):
            with self.subTest(scope=scope), self.assertRaises(bots.Refused):
                f.admit(worker_grant=scope)

    def test_scope_refuses_ambiguous_origins_and_actions(self):
        from pydantic import ValidationError
        from hypermesh_service import bot_worker_grants as grants

        f = self.fixture
        grant = grants.Grant.model_validate(f.scope)
        self.assertEqual(grant.model_dump(mode='json'), f.scope)
        for origin in (
            'http://site.test', 'https://*.site.test', 'https://site.test/path',
            'https://site.test:443', 'https://site.test@another.test', 'https://site.test?',
            'https://site.test\\@another.test', 'https://127.01', 'https://0x7f000001',
        ):
            with self.subTest(origin=origin), self.assertRaises(ValidationError):
                grants.BrowserScope.model_validate(f.browser | {'allowed_origins': [origin]})
        for model, raw in (
            (grants.BrowserScope, f.browser | {'actions': ['execute_script']}),
            (grants.CodingScope, f.coding | {'actions': ['merge']}),
            (grants.CodingScope, f.coding | {'allowed_destinations': ['https://other.test']}),
            (grants.CodingScope, f.coding | {'repository': 'fixture/..'}),
        ):
            with self.subTest(raw=raw), self.assertRaises(ValidationError):
                model.model_validate(raw)


class WorkerGrantRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_current_delegation_is_rechecked_at_the_private_route(self):
        from hypermesh_service import bot_machine_routes, squad_forum_gate

        f = WorkerGrantFixture()
        state = f.state

        async def change(tenant, bot, transition, *, authorize=None, forum_intent=None):
            nonlocal state
            self.assertEqual(tenant, f.f.auth['tenant_id'])
            self.assertEqual(bot, state['bot_id'])
            if authorize:
                extra = await authorize('transaction', state)
                state, output = transition(state, extra)
            else:
                state, output = transition(state)
            return output

        response = Response()
        with (patch.object(bot_routes, 'owner', AsyncMock(return_value=f.f.auth)),
              patch.object(bot_routes, 'tenant', return_value=f.f.auth['tenant_id']),
              patch.object(bot_routes.store, 'change', side_effect=change),
              patch.object(routes, 'current_execution', AsyncMock()),
              patch.object(routes, 'require_squad_forum_admission', AsyncMock()) as admit,
              patch.object(squad_forum_gate, 'require_squad_forum_admission', AsyncMock()) as check,
              patch.object(bot_machine_routes, 'identity', AsyncMock(return_value=f.f.identity)),
              patch.object(routes.time, 'time', return_value=103)):
            accepted = await routes.task(UUID(state['bot_id']), routes.LocalTask(version=1, **f.request),
                                         None, response)
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertEqual(admit.await_args.kwargs['delegation_id'], f.request['delegation_id'])
            state, result = f.claim(state)
            scope = f.check_args(result['task'])
            body = bot_machine_routes.WorkerGrantCheck(
                version=1, request_id=uid(), device_id=f.f.device, assignment_id=f.f.assignment,
                session_id=f.f.session, **{k: v for k, v in scope.items() if k not in ('now', 'identity')},
            )
            view = await bot_machine_routes.worker_grant(UUID(state['bot_id']), body, None, response)
            self.assertEqual(view['grant']['grant_id'], accepted['worker_grant_id'])
            self.assertEqual(view['request_id'], str(body.request_id))
            self.assertEqual(check.await_args.kwargs['delegation_id'], f.request['delegation_id'])
            self.assertNotIn('delegation_id', view)

            check.side_effect = HTTPException(403, 'Grant revoked by Squad owner')
            with self.assertRaises(HTTPException) as revoked:
                await bot_machine_routes.worker_grant(UUID(state['bot_id']), body, None, response)
            self.assertEqual(revoked.exception.status_code, 403)
            check.reset_mock(side_effect=True)
            await routes.revoke_worker_grant(
                UUID(state['bot_id']),
                routes.RevokeWorkerGrant(version=1, project_id=f.project,
                                         source_task_id=f.source_task_id, grant_id=f.scope['grant_id']),
                None, response,
            )
            with self.assertRaises(HTTPException) as refused:
                await bot_machine_routes.worker_grant(UUID(state['bot_id']), body, None, response)
            self.assertEqual(refused.exception.status_code, 409)
            check.assert_not_awaited()


class OwnerTaskStatusTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from contextlib import asynccontextmanager
        from copy import deepcopy
        from unittest.mock import Mock

        import json
        from pathlib import Path

        path = Path(__file__).parent / 'fixtures' / 'squad-task-status.json'
        self.contract = json.loads(path.read_text())
        fixture = ForumIntentTests()
        fixture.setUp()
        self.auth = fixture.f.auth
        self.body = {**self.contract['request'], **fixture.scope}
        self.state, _ = forum.admit(fixture.state, **fixture.intent, delegation_id='d' * 64, now=102)
        self.original = deepcopy(self.state)
        self.task = fixture.task
        self.url = f"/{self.state['bot_id']}/forum/task-status"
        self.database = Mock()
        self.database.execute = AsyncMock(return_value=Mock())
        self.row = self.database.execute.return_value.scalar_one_or_none
        self.row.return_value = self.state

        @asynccontextmanager
        async def transaction(tenant):
            self.assertEqual(tenant, self.auth['tenant_id'])
            yield self.database

        self.enterContext(patch.object(bot_routes.store, 'transaction', transaction))
        self.enterContext(patch.object(bot_routes.store, 'change', side_effect=AssertionError('write')))
        self.owner = self.enterContext(patch.object(bot_routes, 'owner', AsyncMock(return_value=self.auth)))
        self.admit = self.enterContext(patch.object(routes, 'require_squad_forum_admission', AsyncMock()))
        self.execution = self.enterContext(patch.object(routes, 'current_execution', AsyncMock()))
        self.clock = self.enterContext(patch.object(routes.time, 'time', return_value=103))
        self.app = FastAPI()
        self.app.include_router(routes.router)
        self.client = await self.enterAsyncContext(AsyncClient(
            transport=ASGITransport(app=self.app), base_url='http://test'))

    async def test_sdk_fixture_matches_the_dedicated_operation(self):
        spec = self.app.openapi()
        operation = spec['paths']['/{bot_id}/forum/task-status']['post']
        self.assertEqual(operation['operationId'], self.contract['operationId'])
        schema = spec['components']['schemas']['Scope']
        self.assertFalse(schema['additionalProperties'])
        self.assertNotIn('action', schema['properties'])
        routes.Scope.model_validate(self.contract['request'])
        routes.TaskStatus.model_validate(self.contract['success'])

    async def test_read_rechecks_authority_and_does_not_persist_a_transition(self):
        for _ in range(2):
            response = await self.client.post(self.url, json=self.body)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.headers['cache-control'], 'no-store')
            self.assertEqual(response.json(), {**self.contract['success'], 'task_id': self.task})
        self.assertEqual(self.state, self.original)
        self.assertEqual(self.admit.await_count, 2)
        self.assertEqual(self.execution.await_count, 2)
        self.assertTrue(self.admit.await_args.kwargs['recheck_expiry'])
        self.assertFalse(self.admit.await_args.kwargs['owner_control'])
        self.assertEqual(self.admit.await_args.kwargs['agent_principal'], 'fixture')
        self.assertEqual(self.database.execute.await_count, 2)
        for call in self.database.execute.await_args_list:
            query, params = call.args
            self.assertTrue(str(query).strip().startswith('SELECT state FROM visor_bots'))
            self.assertEqual(params, dict(tenant=self.auth['tenant_id'], owner=self.auth['owner_id'],
                                          bot=self.state['bot_id']))

    async def test_read_has_no_control_or_client_supplied_authority(self):
        for extra in ({'action': 'pause'}, {'action': 'resume'}, {'action': None}, {'principal': 'other'}):
            response = await self.client.post(self.url, json={**self.body, **extra})
            self.assertEqual(response.status_code, 422)
        self.database.execute.assert_not_awaited()
        self.owner.side_effect = HTTPException(401)
        self.assertEqual((await self.client.post(self.url, json=self.body)).status_code, 401)
        self.database.execute.assert_not_awaited()

    async def assert_denied(self, **changes):
        response = await self.client.post(self.url, json={**self.body, **changes})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json(), self.contract['denied'])
        self.assertEqual(self.state, self.original)

    async def test_unknown_and_mismatched_scope_are_indistinguishable(self):
        for field in ('source_task_id', 'assignment_id', 'session_id', 'forum_id'):
            await self.assert_denied(**{field: uid()})
        await self.assert_denied(delegation_id='e' * 64)
        self.state['tenant_id'] = uid()
        self.original['tenant_id'] = self.state['tenant_id']
        await self.assert_denied()
        self.state['tenant_id'] = self.original['tenant_id'] = self.auth['tenant_id']
        self.owner.return_value = {**self.auth, 'owner_id': uid()}
        await self.assert_denied()
        self.owner.return_value = self.auth
        self.row.return_value = None
        await self.assert_denied()
        self.admit.assert_not_awaited()

    async def test_revoke_expiry_and_host_loss_fail_closed(self):
        self.admit.side_effect = HTTPException(403, 'revoked')
        await self.assert_denied()
        self.admit.side_effect = None
        self.execution.side_effect = HTTPException(403, 'host unavailable')
        await self.assert_denied()
        self.execution.side_effect = None
        self.clock.return_value = 500
        await self.assert_denied()
