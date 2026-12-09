from copy import deepcopy
from test_bot_continue import ContinueTests
from hypermesh_service import bot_advice as advice, bot_assignment as bots
class AdviceTests(ContinueTests):
    def test_observations_never_change_task_authority(self):
        before=deepcopy(self.runstate());value=dict(observed_at=102,failed_approaches=['same','same','same'],context_used=1,files=['one.py'],blockers=['tool unavailable'],next_step='Change strategy')
        self.state,result=advice.update(self.state,**self.auth,run_id=self.run,revision=before['revision'],observations=value,now=102)
        for key in ('state','identity','deadline','used_tokens','used_chunks','continue_enabled','current','plan'):self.assertEqual(before[key],self.runstate()[key])
        self.assertEqual(result['run']['observations'],value)
        with self.assertRaises(bots.Refused):advice.update(self.state,**self.auth,run_id=self.run,revision=before['revision'],observations=value,now=102)
    def test_future_unbounded_and_control_fields_refused(self):
        for value in [dict(observed_at=103),dict(observed_at=102,action='restart'),dict(observed_at=102,failed_approaches=['x'*129]),dict(observed_at=102,context_used=-1)]:
            with self.assertRaises(bots.Refused):advice.validate(value,102)
