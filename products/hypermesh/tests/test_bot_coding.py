"""Coding queue unit contracts; transports and clock are named fixtures."""
import base64
import json
from copy import deepcopy
from unittest import TestCase
from hypermesh_service import bot_assignment as b, bot_machine as m, bot_coding as c
from test_bot_machine import MachineOperationTests, uid


class CodingTests(TestCase):
    def setUp(self):
        MachineOperationTests.setUp(self)
        self.state['tasks'] = {}
        self.state['capabilities'].append('coding')
        self.body = dict(version=1, tenant_id=self.state['tenant_id'], bot_id=self.state['bot_id'],
            device_id=self.device, assignment_id=self.assignment, session_id=self.session,
            task_id=self.task, operation_id=self.op, prompt='private coding request',
            **{'class':'coding','destination':'owner-route','max_output_tokens':512})
        self.raw = base64.b64encode(json.dumps(self.body).encode()).decode()

    def admit(self, state=None, **overrides):
        return c.admit(state or self.state, **{**self.auth, 'identity':self.identity,
            'task_id':self.task,'project':'/project','submission_base64':self.raw,'now':102,**overrides})

    def claim(self, state, **overrides):
        return c.claim(state, **{'identity':self.identity,'project':'/project','now':102,**overrides})

    def test_private_machine_claim_once_and_complete(self):
        state = self.admit()
        self.assertEqual(self.admit(state),state)
        public = json.dumps(b.public_status(state,now=102))
        self.assertNotIn(self.raw, public)
        self.assertNotIn('/project', public)
        _, task = b.claim(state,secret=self.secret,connection_id=self.connection,now=102)
        self.assertIsNone(task)
        state, result = self.claim(state)
        self.assertEqual(result['task']['payload']['submission_base64'],self.raw)
        for forged in ('completed','failed','cancelled'):
            with self.assertRaises(b.Refused):
                b.finish(state,secret=self.secret,connection_id=self.connection,task_id=self.task,status=forged,now=102)
        state, again = self.claim(state)
        self.assertIsNone(again['task'])
        args = dict(identity=self.identity,task_id=self.task,operation_id=self.op,
                    request_sha256=result['task']['payload']['request_sha256'],now=102)
        state, _ = m.operation(state,**args,command='begin')
        state, fact = m.operation(state,**args,command='complete')
        self.assertEqual(state['tasks'][self.task]['status'],'completed')
        with self.assertRaises(b.Refused): m.operation(state,**args,command='begin')

    def test_wrong_owner_tenant_host_session_and_payload(self):
        for field in self.auth:
            with self.subTest(field=field), self.assertRaises(b.Refused): self.admit(**{field:uid()})
        for field in self.identity:
            with self.subTest(field=field), self.assertRaises(b.Refused):
                self.admit(identity={**self.identity,field:uid()})
        for field in ('tenant_id','bot_id','device_id','assignment_id','session_id','task_id'):
            raw=base64.b64encode(json.dumps({**self.body,field:uid()}).encode()).decode()
            with self.subTest(field=field),self.assertRaises(b.Refused):self.admit(submission_base64=raw)
        for project in ('/','relative','/project/../other','/project\n'):
            with self.assertRaises(b.Refused):self.admit(project=project)
        with self.assertRaises(b.Refused):
            b.dispatch(self.state,**self.auth,task_id=self.task,assignment_id=self.assignment,
                session_id=self.session,capability='coding',payload={},now=102)

    def test_cancel_pause_revoke_expiry_and_lost_delivery(self):
        queued=self.admit()
        _, other=self.claim(queued,project='/other')
        self.assertIsNone(other['task'])
        for action in ('pause','stop','revoke'):
            changed=b.control(queued,**self.auth,action=action,now=102)
            with self.assertRaises(b.Refused):self.claim(changed)
        with self.assertRaises(b.Refused):self.claim(queued,now=500)
        cancelled=b.cancel(queued,**self.auth,task_id=self.task,now=102)
        _, result=self.claim(cancelled)
        self.assertIsNone(result['task'])
        delivered,_=self.claim(queued)
        restarted=b.heartbeat(delivered,secret=self.secret,connection_id=uid(),local_consent=True,now=103)
        self.assertEqual(restarted['tasks'][self.task]['status'],'unknown')
        restarted=b.heartbeat(restarted,secret=self.secret,connection_id=restarted['connection_id'],local_consent=True,now=104)
        _,result=self.claim(restarted,now=104)
        self.assertIsNone(result['task'])

    def test_changed_duplicate_and_operation_are_refused(self):
        state=self.admit()
        raw=base64.b64encode(json.dumps({**self.body,'prompt':'changed'}).encode()).decode()
        with self.assertRaises(b.Refused):self.admit(state,submission_base64=raw)
        state,result=self.claim(state)
        args=dict(identity=self.identity,task_id=self.task,operation_id=uid(),
                  request_sha256=result['task']['payload']['request_sha256'],command='begin',now=102)
        with self.assertRaises(b.Refused):m.operation(state,**args)
