from copy import deepcopy
import unittest
from hypermesh_service import bot_phone as phone, bot_machine as machine, bot_assignment as bots
import test_bot_machine as fixtures
uid = fixtures.uid


class PhoneGrantTests(unittest.TestCase):
    def setUp(self):
        f = fixtures.MachineOperationTests(); f.setUp(); self.f = f
        self.client = dict(**f.auth, owner_sub='owner', device_id=uid(), request_id=uid())
        self.grant_args = dict(**f.auth, device_id=self.client['device_id'],
            enrollment_id=self.client['request_id'], assignment_id=f.assignment,
            session_id=f.session, expires_at=110, now=102)
        self.state = phone.grant(f.state, **self.grant_args)
        self.args = dict(client=self.client, assignment_id=f.assignment, session_id=f.session,
            task_id=f.task, operation_id=f.op, request_sha256='b'*64, now=102)

    def test_phone_and_execution_identities_remain_distinct(self):
        state, fact = phone.operation(self.state, **self.args, command='begin')
        self.assertEqual(fact['device_id'], self.f.device)
        self.assertEqual(fact['caller_device_id'], self.client['device_id'])
        self.assertEqual(fact['expires_at'], 110)
        self.assertEqual(state['machine_binding'], self.f.state['machine_binding'])
        self.assertNotIn('phone_grants', bots.public_status(state, now=102))
        with self.assertRaises(bots.Refused):
            machine.operation(state, **self.f.args, command='check')

    def test_wrong_owner_enrollment_session_and_expiry(self):
        for field in ('tenant_id', 'owner_id', 'owner_sub', 'device_id', 'request_id'):
            with self.subTest(field=field), self.assertRaises(bots.Refused):
                phone.operation(self.state, **{**self.args, 'client': {**self.client, field: uid()}}, command='begin')
        for field in ('assignment_id', 'session_id'):
            with self.subTest(field=field), self.assertRaises(bots.Refused):
                phone.operation(self.state, **{**self.args, field: uid()}, command='begin')
        with self.assertRaises(bots.Refused):
            phone.operation(self.state, **{**self.args, 'now': 110}, command='begin')

    def test_revocation_and_regrant_cannot_resume_consumed_work(self):
        state, _ = phone.operation(self.state, **self.args, command='begin')
        revoked = phone.grant(state, **self.grant_args, revoke=True)
        with self.assertRaises(bots.Refused): phone.operation(revoked, **self.args, command='check')
        restored = phone.grant(revoked, **self.grant_args)
        with self.assertRaises(bots.Refused): phone.operation(restored, **self.args, command='check')
        with self.assertRaises(bots.Refused): phone.operation(restored, **self.args, command='begin')

    def test_existing_host_controls_and_exact_task_still_apply(self):
        for action in ('pause', 'stop', 'revoke'):
            state = bots.control(self.state, **self.f.auth, action=action, now=102)
            with self.assertRaises(bots.Refused): phone.operation(state, **self.args, command='begin')
        with self.assertRaises(bots.Refused):
            phone.operation(self.state, **{**self.args, 'request_sha256': 'c'*64}, command='begin')
        state, _ = phone.operation(self.state, **self.args, command='begin')
        _, fact = phone.operation(state, **self.args, command='cancel')
        self.assertEqual(fact['state'], 'unknown')

    def test_owner_admission_delivers_exact_prompt_without_worker_claim(self):
        state = deepcopy(self.state)
        state['tasks'] = {}
        args = {k:v for k,v in self.args.items() if k != 'operation_id'}
        admitted, fact = phone.admit_prompt(state, **args)
        self.assertEqual(admitted['tasks'][self.f.task]['status'], 'delivered')
        self.assertEqual(admitted['tasks'][self.f.task]['editor_deadline'], 110)
        self.assertNotIn('machine_operations', admitted)
        self.assertNotIn('device_id', fact)
        completed, _ = phone.operation(admitted, **self.args, command='begin')
        completed, _ = phone.operation(completed, **self.args, command='complete')
        self.assertEqual(completed['tasks'][self.f.task]['status'], 'completed')
        with self.assertRaises(bots.Refused): phone.admit_prompt(admitted, **args)

    def test_owner_admission_requires_grant_and_live_host_consent(self):
        state = deepcopy(self.state)
        state['tasks'] = {}
        args = {k:v for k,v in self.args.items() if k != 'operation_id'}
        for field, value in [('phone_grants', {}), ('local_consent', False),
                             ('heartbeat_at', 0), ('desired', 'paused')]:
            with self.subTest(field=field), self.assertRaises(bots.Refused):
                phone.admit_prompt({**state, field:value}, **args)
