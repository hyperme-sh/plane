"""Durable Continue unit contracts, serialized state and named machine fixtures."""
import base64
import json
from copy import deepcopy
from unittest import TestCase
from hypermesh_service import bot_assignment as b, bot_machine as m, bot_coding as c, bot_continue as loop
from test_bot_coding import CodingTests
from test_bot_machine import uid

class ContinueTests(TestCase):
    def setUp(self):
        CodingTests.setUp(self)
        self.first,self.second=self.task,uid();self.run=uid()
        body={**self.body,'task_id':self.second,'operation_id':uid()}
        self.plan=dict(version=1,workspace='/project',goal='Two bounded coding turns',completion='Both responses checked',
            chunks=[dict(id=self.first,depends_on=[],completion='Nonempty response',submission_base64=self.raw),
                    dict(id=self.second,depends_on=[self.first],completion='Nonempty response',submission_base64=base64.b64encode(json.dumps(body).encode()).decode())],
            budgets=dict(seconds=200,tokens=4096,chunks=2))
        self.state,_=loop.start(self.state,**self.auth,identity=self.identity,run_id=self.run,plan=self.plan,now=102)
    def runstate(self,state=None):return (state or self.state)['coding_runs'][self.run]
    def advance(self,cid,**kwargs):
        self.state,result=loop.advance(self.state,identity=self.identity,project='/project',run_id=self.run,
            revision=self.runstate()['revision'],chunk_id=cid,now=102,**kwargs)
        return result
    def finish(self,cid,outcome='passed'):
        self.state,reply=c.claim(self.state,identity=self.identity,project='/project',now=102)
        self.assertEqual(reply['task']['id'],cid)
        payload=reply['task']['payload'];args=dict(identity=self.identity,task_id=cid,operation_id=payload['operation_id'],request_sha256=payload['request_sha256'],now=102)
        self.state,_=m.operation(self.state,**args,command='begin')
        self.state,_=m.operation(self.state,**args,command='complete')
        self.state,result=loop.record(self.state,identity=self.identity,project='/project',run_id=self.run,chunk_id=cid,outcome=outcome,output_sha256='a'*64,now=102)
        return result
    def control(self,action):
        self.state,result=loop.control(self.state,**self.auth,run_id=self.run,revision=self.runstate()['revision'],action=action,now=102)
        return result
    def test_two_chunks_and_restart_between_them(self):
        self.assertTrue(self.runstate()['continue_enabled'])
        self.advance(self.first);self.finish(self.first)
        self.state=json.loads(json.dumps(self.state))
        self.state=b.heartbeat(self.state,secret=self.secret,connection_id=uid(),local_consent=False,now=103)
        self.state=b.heartbeat(self.state,secret=self.secret,connection_id=self.state['connection_id'],local_consent=True,now=104)
        self.state,result=loop.advance(self.state,identity=self.identity,project='/project',run_id=self.run,revision=self.runstate()['revision'],chunk_id=self.second,now=104)
        # The next bounded turn uses the current connection, never the old worker.
        self.state,reply=c.claim(self.state,identity=self.identity,project='/project',now=104)
        payload=reply['task']['payload'];args=dict(identity=self.identity,task_id=self.second,operation_id=payload['operation_id'],request_sha256=payload['request_sha256'],now=104)
        self.state,_=m.operation(self.state,**args,command='begin');self.state,_=m.operation(self.state,**args,command='complete')
        self.state,result=loop.record(self.state,identity=self.identity,project='/project',run_id=self.run,chunk_id=self.second,outcome='passed',output_sha256='b'*64,now=104)
        self.assertEqual(result['run']['state'],'completed');self.assertEqual(result['run']['used_chunks'],2)
        public=json.dumps(b.public_status(self.state,now=104));self.assertNotIn(self.raw,public);self.assertNotIn(self.plan['goal'],public)
    def test_dependencies_duplicate_advance_and_lost_response(self):
        with self.assertRaises(b.Refused):self.advance(self.second)
        self.advance(self.first)
        with self.assertRaises(b.Refused):self.advance(self.first)
        self.state,_=c.claim(self.state,identity=self.identity,project='/project',now=102)
        self.state=b.heartbeat(self.state,secret=self.secret,connection_id=uid(),local_consent=False,now=103)
        self.state,result=loop.snapshot(self.state,identity=self.identity,project='/project',now=103)
        self.assertEqual(result['run']['state'],'external-blocker')
        self.assertEqual(self.state['tasks'][self.first]['status'],'unknown')
        self.assertNotIn(self.second,self.state['tasks'])
    def test_continue_off_allows_active_to_finish_but_not_next(self):
        self.advance(self.first);self.control('continue-off');self.finish(self.first)
        self.assertEqual(self.runstate()['state'],'paused')
        with self.assertRaises(b.Refused):self.advance(self.second)
        self.control('continue-on');self.advance(self.second)
    def test_pause_survives_reconnect_and_cancels_active(self):
        self.advance(self.first);self.state,_=c.claim(self.state,identity=self.identity,project='/project',now=102)
        self.control('pause');self.assertTrue(self.state['tasks'][self.first]['cancel_requested'])
        self.state=b.heartbeat(self.state,secret=self.secret,connection_id=uid(),local_consent=False,now=103)
        self.state,result=loop.snapshot(self.state,identity=self.identity,project='/project',now=103)
        self.assertEqual(result['run']['state'],'paused')
        with self.assertRaises(b.Refused):self.control('resume')
    def test_all_stop_reasons_and_limits(self):
        for outcome in ('needs-input','external-blocker','limit'):
            with self.subTest(outcome=outcome):
                self.setUp();self.advance(self.first);self.finish(self.first,outcome)
                self.assertEqual(self.runstate()['state'],outcome)
        self.setUp();self.runstate()['plan']['budgets']['tokens']=1;self.advance(self.first)
        self.assertEqual(self.runstate()['state'],'limit');self.assertEqual(self.state['tasks'],{})
        self.setUp();self.state,result=loop.snapshot(self.state,identity=self.identity,project='/project',now=303)
        self.assertEqual(result['run']['state'],'limit')
    def test_stale_control_and_changed_plan_refused(self):
        with self.assertRaises(b.Refused):loop.control(self.state,**self.auth,run_id=self.run,revision=99,action='stop',now=102)
        changed=deepcopy(self.plan);changed['goal']='changed'
        with self.assertRaises(b.Refused):loop.start(self.state,**self.auth,identity=self.identity,run_id=self.run,plan=changed,now=102)
        self.advance(self.first)
        same,_=loop.start(self.state,**self.auth,identity=self.identity,run_id=self.run,plan=self.plan,now=102)
        self.assertEqual(same,self.state)

    def test_starting_with_continue_off_is_durable(self):
        self.state.pop('coding_runs');self.state.pop('selected_coding_run')
        self.state,result=loop.start(self.state,**self.auth,identity=self.identity,run_id=self.run,plan=self.plan,continue_enabled=False,now=102)
        self.assertEqual(result['state'],'paused');self.assertFalse(result['continue_enabled'])
        self.state,result=loop.snapshot(self.state,identity=self.identity,project='/project',now=103)
        self.assertEqual(result['run']['state'],'paused')

    def test_late_result_reconciles_status_poll_without_clearing_pause(self):
        self.advance(self.first)
        self.state,reply=c.claim(self.state,identity=self.identity,project='/project',now=102)
        p=reply['task']['payload'];args=dict(identity=self.identity,task_id=self.first,operation_id=p['operation_id'],request_sha256=p['request_sha256'],now=102)
        self.state,_=m.operation(self.state,**args,command='begin');self.state,_=m.operation(self.state,**args,command='complete')
        self.state,result=loop.snapshot(self.state,identity=self.identity,project='/project',now=102)
        self.assertEqual(result['run']['state'],'needs-input')
        self.state,result=loop.record(self.state,identity=self.identity,project='/project',run_id=self.run,chunk_id=self.first,outcome='passed',output_sha256='a'*64,now=102)
        self.assertEqual(result['run']['state'],'running');self.assertIsNone(result['run']['current'])
        self.advance(self.second)

    def test_noncanonical_chunk_id_is_refused_before_admission(self):
        self.state.pop('coding_runs');self.state.pop('selected_coding_run')
        self.plan['chunks'][0]['id']=self.first.upper()
        with self.assertRaises(b.Refused):loop.start(self.state,**self.auth,identity=self.identity,run_id=self.run,plan=self.plan,now=102)

    def test_deadline_cancels_queued_chunk_and_queue_busy_stops(self):
        self.advance(self.first)
        self.state,result=loop.snapshot(self.state,identity=self.identity,project='/project',now=303)
        self.assertEqual(result['run']['state'],'limit');self.assertEqual(self.state['tasks'][self.first]['status'],'cancelled')
        self.setUp();self.state['tasks'][uid()]={'status':'queued'}
        result=self.advance(self.first)
        self.assertEqual(result['run']['state'],'external-blocker');self.assertEqual(result['run']['reason'],'existing-queue-busy')
    def test_tracking_rejects_credentials_and_noncentral_urls(self):
        for url in ('https://github.com/a/b/issues/1?token=secret','https://elsewhere.test/1'):
            self.setUp();self.state.pop('coding_runs');self.state.pop('selected_coding_run');self.plan['tracking']=[url]
            with self.assertRaises(b.Refused):loop.start(self.state,**self.auth,identity=self.identity,run_id=self.run,plan=self.plan,now=102)

    def test_owner_can_prepare_task_while_local_input_is_paused(self):
        self.state.pop('coding_runs');self.state.pop('selected_coding_run');self.state['local_consent']=False
        self.state,result=loop.start(self.state,**self.auth,identity=self.identity,run_id=self.run,plan=self.plan,now=102)
        self.assertTrue(result['continue_enabled'])
        with self.assertRaises(b.Refused):self.advance(self.first)

    def test_completed_check_reconciles_while_explicit_pause_is_preserved(self):
        self.advance(self.first)
        self.state,reply=c.claim(self.state,identity=self.identity,project='/project',now=102)
        p=reply['task']['payload'];args=dict(identity=self.identity,task_id=self.first,operation_id=p['operation_id'],request_sha256=p['request_sha256'],now=102)
        self.state,_=m.operation(self.state,**args,command='begin');self.state,_=m.operation(self.state,**args,command='complete')
        self.control('pause')
        self.state,result=loop.record(self.state,identity=self.identity,project='/project',run_id=self.run,chunk_id=self.first,outcome='passed',output_sha256='a'*64,now=102)
        self.assertEqual(result['run']['state'],'paused');self.assertIsNone(result['run']['current'])
        self.control('resume');self.advance(self.second)

    def test_pause_unclaimed_chunk_resumes_without_second_budget_charge(self):
        self.advance(self.first)
        before=(self.runstate()['used_chunks'],self.runstate()['used_tokens'])
        self.control('pause')
        self.assertEqual(self.state['tasks'][self.first]['status'],'queued')
        self.state,reply=c.claim(self.state,identity=self.identity,project='/project',now=102)
        self.assertIsNone(reply['task'])
        self.state=json.loads(json.dumps(self.state))
        self.control('resume');self.finish(self.first)
        self.assertEqual((self.runstate()['used_chunks'],self.runstate()['used_tokens']),before)
        self.advance(self.second)
        self.control('stop')
        self.assertEqual(self.state['tasks'][self.second]['status'],'cancelled')
        with self.assertRaises(b.Refused):self.control('resume')

    def test_unclaimed_chunk_cannot_be_claimed_after_deadline_without_poll(self):
        self.advance(self.first)
        self.state['heartbeat_at']=303
        self.state,reply=c.claim(self.state,identity=self.identity,project='/project',now=303)
        self.assertIsNone(reply['task'])
