import unittest
import uuid
from hypermesh_service import bot_assignment as b, bot_machine as m


def uid(): return str(uuid.uuid4())


class MachineOperationTests(unittest.TestCase):
    def setUp(self):
        self.auth = dict(tenant_id=uid(), owner_id=uid())
        self.secret = 'hm_bot_' + 'a'*64
        self.device, self.org, self.assignment, self.session, self.connection = [uid() for _ in range(5)]
        self.identity = dict(device_id=self.device, organization_id=self.org, owner_sub='owner', assignment_id=self.assignment, session_id=self.session)
        self.state = b.enroll(bot_id=uid(), **self.auth, secret=self.secret, mode='interactive', platform='linux', capabilities=['prompt'], now=100)
        self.state = m.bind(self.state, **self.auth, device_id=self.device, organization_id=self.org, owner_sub='owner', now=100)
        self.state = b.assign(self.state, **self.auth, session_id=self.session, assignment_id=self.assignment, expires_at=500, now=100)
        self.state = b.control(self.state, **self.auth, action='resume', now=100)
        for now in (100, 101):
            self.state = b.heartbeat(self.state, secret=self.secret, connection_id=self.connection, local_consent=True, now=now)
        self.task, self.op = uid(), uid()
        self.state = b.dispatch(self.state, **self.auth, task_id=self.task, assignment_id=self.assignment, session_id=self.session, capability='prompt', payload={'version':1,'request_sha256':'b'*64}, now=101)
        self.state, _ = b.claim(self.state, secret=self.secret, connection_id=self.connection, now=101)
        self.args = dict(identity=self.identity, task_id=self.task, operation_id=self.op, request_sha256='b'*64, now=102)

    def test_begin_once_check_and_complete(self):
        active, fact = m.operation(self.state, **self.args, command='begin')
        self.assertEqual(fact['principal'], 'owner')
        self.assertEqual(fact['organization_id'], self.org)
        self.assertLessEqual(fact['expires_at'], 112)
        with self.assertRaises(m.Refused): m.operation(active, **self.args, command='begin')
        checked, _ = m.operation(active, **self.args, command='check')
        done, fact = m.operation(checked, **self.args, command='complete')
        self.assertEqual(fact['state'], 'completed')
        with self.assertRaises(m.Refused): m.operation(done, **self.args, command='check')
        # Replacing the operation UUID cannot replay the consumed task.
        with self.assertRaises(m.Refused): m.operation(done, **{**self.args,'operation_id':uid()}, command='begin')

    def test_wrong_binding_or_digest_refused(self):
        for field in self.identity:
            with self.subTest(field=field), self.assertRaises(m.Refused):
                m.operation(self.state, **{**self.args,'identity':{**self.identity,field:uid()}}, command='begin')
        with self.assertRaises(m.Refused): m.operation(self.state, **{**self.args,'request_sha256':'c'*64}, command='begin')

    def test_pause_revocation_disconnect_and_cancellation(self):
        active, _ = m.operation(self.state, **self.args, command='begin')
        for action in ('pause','stop','revoke'):
            changed = b.control(active, **self.auth, action=action, now=103)
            with self.assertRaises(b.Refused): m.operation(changed, **self.args, command='check')
        cancelled = b.cancel(active, **self.auth, task_id=self.task, now=103)
        with self.assertRaises(m.Refused): m.operation(cancelled, **self.args, command='check')
        with self.assertRaises(m.Refused): m.operation(active, **{**self.args,'now':117}, command='check')
        cancelled, fact = m.operation(active, **self.args, command='cancel')
        self.assertEqual(fact['state'], 'unknown')
        with self.assertRaises(m.Refused): m.operation(cancelled, **self.args, command='begin')

    def test_preview_context_is_not_execution_admission(self):
        paused = b.control(self.state, **self.auth, action='pause', now=102)
        self.assertEqual(m.context(paused, **self.identity, now=102)['device_id'], self.device)
        with self.assertRaises(m.Refused): m.operation(paused, **self.args, command='begin')
        self.assertNotIn('machine_operations', paused)

    def test_machine_internals_are_not_in_public_status(self):
        active, _ = m.operation(self.state, **self.args, command='begin')
        status = b.public_status(active, now=102)
        self.assertNotIn('machine_binding', status)
        self.assertNotIn('machine_operations', status)

    def test_admission_cannot_outlive_heartbeat(self):
        active, fact = m.operation(self.state, **{**self.args,'now':115}, command='begin')
        self.assertEqual(fact['expires_at'],116)
        _, fact = m.operation(active, **{**self.args,'now':115.5}, command='check')
        self.assertEqual(fact['expires_at'],116)


class OwnerEditorPromptTests(unittest.TestCase):
    def setUp(self):
        MachineOperationTests.setUp(self)
        self.state['tasks'] = {}

    def admit(self, **changes):
        args = dict(**self.auth, identity=self.identity, task_id=self.task, request_sha256='b'*64, now=102)
        args.update(changes)
        return m.admit_prompt(self.state, **args)

    def test_owner_admits_exact_turn_once_and_completion_releases_queue(self):
        state, fact = self.admit()
        self.assertEqual(state['tasks'][self.task]['status'],'delivered')
        with self.assertRaises(b.Refused):
            m.admit_prompt(state, **self.auth, identity=self.identity, task_id=self.task, request_sha256='b'*64, now=102)
        active, _ = m.operation(state, **self.args, command='begin')
        done, _ = m.operation(active, **self.args, command='complete')
        self.assertEqual(done['tasks'][self.task]['status'],'completed')
        self.assertEqual(fact['request_sha256'],'b'*64)

    def test_owner_and_current_consent_required(self):
        with self.assertRaises(b.Refused): self.admit(owner_id=uid())
        with self.assertRaises(b.Refused): self.admit(identity={**self.identity,'device_id':uid()})
        self.state['local_consent']=False
        with self.assertRaises(b.Refused): self.admit()

    def test_lost_admission_expires_without_requeue(self):
        state, _ = self.admit()
        for now in range(110,411,10):
            state=b.heartbeat(state,secret=self.secret,connection_id=self.connection,local_consent=True,now=now)
        self.assertEqual(state['tasks'][self.task]['status'],'unknown')
        with self.assertRaises(b.Refused): m.operation(state,**{**self.args,'now':410},command='begin')


class ActiveAccessContextTests(unittest.TestCase):
    def setUp(self):
        MachineOperationTests.setUp(self)
    def test_local_access_context_requires_current_consent(self):
        fact=m.active_context(self.state,**self.identity,now=115)
        self.assertEqual(fact['expires_at'],116)
        for field,value in [('local_consent',False),('desired','paused'),('connection_id',None)]:
            with self.subTest(field=field),self.assertRaises(m.Refused):
                m.active_context({**self.state,field:value},**self.identity,now=102)
        with self.assertRaises(m.Refused):m.active_context(self.state,**self.identity,now=116)
