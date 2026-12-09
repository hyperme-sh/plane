from unittest import TestCase
from copy import deepcopy
from hypermesh_service import bot_repair as repair, bot_continue as loop, bot_machine as machine, bot_coding as coding, bot_assignment as bots
import test_bot_continue as fixtures
from test_bot_machine import uid

class RepairTests(TestCase):
    def setUp(self):
        fixtures.ContinueTests.setUp(self)
        self.state['coding_runs']={};self.state.pop('selected_coding_run',None)
        self.plan['budgets']['tokens']=16000
        self.plan['budgets']['money']={'currency':'USD','limit_micros':100}
        self.plan['execution']={'files':['file.py'],'checks':['unit'],'max_repairs':1}
        self.state,_=loop.start(self.state,**self.auth,identity=self.identity,run_id=self.run,plan=self.plan,now=102)
    def advance(self):
        run=self.state['coding_runs'][self.run]
        self.state,_=loop.advance(self.state,identity=self.identity,project='/project',run_id=self.run,revision=run['revision'],chunk_id=self.first,context='selected file contents',now=102)
        self.state,reply=coding.claim(self.state,identity=self.identity,project='/project',now=102)
        task=reply['task'];p=task['payload']
        args=dict(identity=self.identity,task_id=task['id'],operation_id=p['operation_id'],request_sha256=p['request_sha256'],now=102)
        self.state,_=machine.operation(self.state,**args,command='begin',money_capable=True)
        self.state,_=machine.operation(self.state,**args,command='complete')
        return task['id']
    def record(self,task,outcome,sha='a'*64):
        self.state,reply=loop.record(self.state,identity=self.identity,project='/project',run_id=self.run,chunk_id=task,outcome=outcome,output_sha256=sha,feedback='unit check failed',workspace_sha256='c'*64,now=102)
        return reply['run']
    def test_failed_check_repairs_with_new_operation_and_preserves_budget(self):
        first=self.advance();used=self.state['coding_runs'][self.run]['used_tokens']
        result=self.record(first,'check-failed');self.assertEqual(result['reason'],'repair-ready')
        self.state=deepcopy(self.state)
        second=self.advance();self.assertNotEqual(first,second)
        result=self.record(second,'passed','b'*64)
        self.assertEqual(result['results'][self.first]['state'],'passed')
        self.assertGreater(result['used_tokens'],used)
    def test_repair_limit_and_no_progress(self):
        first=self.advance();self.record(first,'check-failed')
        second=self.advance();result=self.record(second,'check-failed')
        self.assertEqual((result['state'],result['reason']),('needs-input','repair-no-progress'))
        self.setUp();first=self.advance();self.record(first,'check-failed')
        second=self.advance();result=self.record(second,'check-failed','b'*64)
        self.assertEqual(result['reason'],'repair-limit')
    def test_pause_between_check_and_result_is_preserved(self):
        task=self.advance();run=self.state['coding_runs'][self.run]
        self.state,_=loop.control(self.state,**self.auth,run_id=self.run,revision=run['revision'],action='pause',now=102)
        result=self.record(task,'check-failed');self.assertEqual(result['state'],'paused')
    def test_work_duplicate_stale_and_pause_refused(self):
        task=self.advance();args=dict(identity=self.identity,project='/project',run_id=self.run,task_id=task,generation=1,action_id=uid(),digest='a'*64,phase='begin',now=102)
        self.state,_=repair.work(self.state,**args)
        with self.assertRaises(bots.Refused):repair.work(self.state,**args)
        for change in ({'generation':2},{'task_id':uid()},{'digest':'b'*64},{'now':133}):
            with self.subTest(change=change),self.assertRaises(bots.Refused):repair.work(self.state,**{**args,'phase':'check',**change})
        self.state,_=repair.work(self.state,**{**args,'phase':'complete'})
        with self.assertRaises(bots.Refused):repair.work(self.state,**{**args,'phase':'check'})

    def test_repairs_do_not_expand_declared_chunk_cap(self):
        self.state['coding_runs'][self.run]['plan']['budgets']['chunks']=1
        first=self.advance();self.record(first,'passed')
        run=self.state['coding_runs'][self.run]
        second=self.plan['chunks'][1]['id']
        self.state,reply=loop.advance(self.state,identity=self.identity,project='/project',run_id=self.run,revision=run['revision'],chunk_id=second,context='selected file contents',now=102)
        self.assertEqual(reply['run']['state'],'limit')
        self.assertEqual(reply['run']['used_chunks'],1)
    def test_unhashable_scope_and_directory_refused(self):
        for field,value in [('files',[{}]),('checks',[{}]),('files',['.'])]:
            plan=deepcopy(self.plan['execution']);plan[field]=value
            with self.subTest(field=field,value=value),self.assertRaises(bots.Refused):repair.validate(plan)

    def test_checked_snapshot_survives_advancing_to_another_chunk(self):
        first=self.advance();result=self.record(first,'passed')
        run=self.state['coding_runs'][self.run]
        self.state,result=loop.advance(self.state,identity=self.identity,project='/project',run_id=self.run,revision=run['revision'],chunk_id=self.plan['chunks'][1]['id'],context='same reviewed files',now=102)
        self.assertEqual(result['run']['checked_workspace_sha256'],'c'*64)
        self.assertEqual(result['run']['checked_outcome'],'passed')
