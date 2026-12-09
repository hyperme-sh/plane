import json
from copy import deepcopy
from test_bot_continue import ContinueTests
from test_bot_machine import uid
from hypermesh_service import bot_handoff as handoff, bot_continue as loop, bot_coding as coding, bot_machine as machine, bot_assignment as bots
class HandoffTests(ContinueTests):
    def switch(self,action='restart',request_id=None,revision=None):
        self.state,result=handoff.change(self.state,**self.auth,run_id=self.run,revision=revision or self.runstate()['revision'],request_id=request_id or uid(),action=action,now=102)
        return result
    def test_atomic_checkpoint_retry_and_competing_replacement(self):
        before=deepcopy(self.state);request=uid();revision=self.runstate()['revision']
        discarded,result=handoff.change(self.state,**self.auth,run_id=self.run,revision=revision,request_id=request,action='restart',now=102)
        self.assertEqual(self.state,before) # crash before row commit leaves old owner
        result=self.switch(request_id=request,revision=revision);worker=result['handoff']['new_worker']
        again=self.switch(request_id=request,revision=revision);self.assertEqual(again['handoff']['new_worker'],worker)
        with self.assertRaises(bots.Refused):self.switch(request_id=uid(),revision=revision)
        self.assertEqual(len(self.runstate()['handovers']),1)
    def test_completed_work_fenced_and_new_prompt_reads_checkpoint(self):
        self.advance(self.first);self.finish(self.first);before=deepcopy(self.runstate());old=self.state['tasks'][self.first]['payload']
        self.switch()
        for k in ('identity','deadline','used_tokens','used_chunks','continue_enabled','results'):self.assertEqual(self.runstate()[k],before[k])
        with self.assertRaises(machine.Refused):machine.operation(self.state,identity=self.identity,task_id=self.first,operation_id=old['operation_id'],request_sha256=old['request_sha256'],command='cancel',now=102)
        self.advance(self.second)
        self.state,result=coding.claim(self.state,identity=self.identity,project='/project',worker_generation=1,now=102);self.assertIsNone(result['task'])
        self.state,result=coding.claim(self.state,identity=self.identity,project='/project',worker_generation=2,now=102);self.assertEqual(result['task']['id'],self.second)
        body,_=coding.submission(result['task']['payload']['submission_base64'],self.state,self.identity,self.second);self.assertIn('Task handoff',body['prompt']);self.assertIn(self.first,body['prompt'])
    def test_pause_retirement_and_uncertain_work(self):
        self.control('pause');self.control('continue-off');self.switch();self.assertEqual(self.runstate()['state'],'paused');self.assertFalse(self.runstate()['continue_enabled'])
        result=self.switch('retire');self.assertTrue(result['handoff']['unfinished']);self.assertIsNone(self.runstate()['worker_id'])
        with self.assertRaises(bots.Refused):self.control('resume')
        self.state=json.loads(json.dumps(self.state));self.switch('reassign');self.assertEqual(self.runstate()['state'],'paused');self.assertFalse(self.runstate()['continue_enabled'])
        self.control('continue-on');self.control('resume');self.advance(self.first)
        with self.assertRaises(bots.Refused):self.switch()
        self.state,_=coding.claim(self.state,identity=self.identity,project='/project',worker_generation=self.runstate()['worker_generation'],now=102)
        self.state['tasks'][self.first]['status']='unknown'
        with self.assertRaises(bots.Refused):self.switch()
    def test_completed_operation_cannot_be_downgraded_and_large_checkpoint_stops(self):
        self.advance(self.first);self.finish(self.first);old=self.state['tasks'][self.first]['payload']
        with self.assertRaises(machine.Refused):machine.operation(self.state,identity=self.identity,task_id=self.first,operation_id=old['operation_id'],request_sha256=old['request_sha256'],command='cancel',now=102)
        self.switch();self.runstate()['checkpoint']['goal']='x'*40000
        result=self.advance(self.second);self.assertEqual(result['run']['state'],'needs-input');self.assertEqual(result['run']['reason'],'handoff-context-too-large');self.assertNotIn(self.second,self.state['tasks'])

    def test_retired_worker_cannot_be_retired_twice_but_owner_can_stop_task(self):
        self.switch('retire');before=deepcopy(self.runstate())
        with self.assertRaises(bots.Refused):self.switch('retire')
        self.assertEqual(self.runstate(),before)
        self.control('stop');self.assertTrue(self.runstate()['stopped'])

    def test_latest_handoff_uses_generation_after_object_key_reordering(self):
        self.switch(request_id='ffffffff-ffff-4fff-8fff-ffffffffffff')
        self.switch('retire',request_id='00000001-0000-4000-8000-000000000001')
        self.state=json.loads(json.dumps(self.state,sort_keys=True))
        view=loop.view(self.runstate())
        self.assertEqual(view['worker_generation'],3);self.assertIsNone(view['worker_id'])
        self.assertEqual(view['last_handoff']['generation'],3);self.assertEqual(view['last_handoff']['action'],'retire')
