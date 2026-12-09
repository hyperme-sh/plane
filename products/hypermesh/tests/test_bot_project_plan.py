from copy import deepcopy
from test_bot_continue import ContinueTests
from hypermesh_service import bot_project_plan as project, bot_continue as loop, bot_assignment as bots
class ProjectTests(ContinueTests):
    def metadata(self):
        return dict(settings=dict(style='vertical-slices',wip=1,completion='Acceptance checked',stop='Stop on failed check'),budget=dict(capacity=8192,input=3072,tools=2048,checks=1024,handoff=1024,output=1024,source='unknown-conservative',model='unknown'),units=[dict(chunk_id=c['id'],issue='https://github.com/a/b/issues/1',outcome='One outcome',scope='One file',assignment_id=self.identity['assignment_id']) for c in self.plan['chunks']])
    def test_style_change_preserves_completed_work_and_authority(self):
        self.runstate()['plan']['project']=self.metadata();self.advance(self.first);self.finish(self.first)
        before=deepcopy(self.runstate());settings={**before['plan']['project']['settings'],'style':'spike','wip':2}
        self.state,result=project.change(self.state,**self.auth,run_id=self.run,revision=before['revision'],value=settings,now=102)
        after=self.runstate()
        for key in ('results','plan','used_tokens','used_chunks','identity','continue_enabled','deadline'):self.assertEqual(after[key],before[key])
        self.assertEqual(result['run']['project_settings']['style'],'spike')
        with self.assertRaises(bots.Refused):project.change(self.state,**self.auth,run_id=self.run,revision=before['revision'],value=settings,now=102)
    def test_metadata_is_bound_to_declared_chunks_and_assignment(self):
        value=self.metadata();project.validate(value,self.plan['chunks'],self.identity['assignment_id'])
        value['units'][0]['assignment_id']='other'
        with self.assertRaises(bots.Refused):project.validate(value,self.plan['chunks'],self.identity['assignment_id'])
        value=self.metadata();value['budget']['input']+=1
        with self.assertRaises(bots.Refused):project.validate(value,self.plan['chunks'],self.identity['assignment_id'])
