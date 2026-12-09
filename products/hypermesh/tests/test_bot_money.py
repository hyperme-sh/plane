from unittest import TestCase
from copy import deepcopy
from hypermesh_service import bot_money as money, bot_continue as loop, bot_coding as coding, bot_machine as machine, bot_assignment as bots
import test_bot_continue as fixtures
from test_bot_machine import uid

class MoneyTests(TestCase):
    def setUp(self):
        fixtures.ContinueTests.setUp(self)
        self.state['coding_runs']={};self.state.pop('selected_coding_run',None)
        self.plan['budgets']['money']={'currency':'USD','limit_micros':100}
        self.state,_=loop.start(self.state,**self.auth,identity=self.identity,run_id=self.run,plan=self.plan,now=102)
        self.state,_=loop.advance(self.state,identity=self.identity,project='/project',run_id=self.run,revision=1,chunk_id=self.first,now=102)
        self.state,reply=coding.claim(self.state,identity=self.identity,project='/project',now=102)
        payload=reply['task']['payload']
        self.args=dict(identity=self.identity,task_id=self.first,operation_id=payload['operation_id'],request_sha256=payload['request_sha256'],now=102)
        with self.assertRaises(bots.Refused):machine.operation(self.state,**self.args,command='begin')
        self.assertNotIn(self.args['operation_id'],self.state.get('machine_operations',{}))
        self.state,fact=machine.operation(self.state,**self.args,command='begin',money_capable=True)
        self.assertEqual(fact['money_currency'],'USD')
    def reserve(self,amount,**extra):
        args=dict(self.args,attempt_id=uid(),currency='USD',maximum_micros=amount,price_source='configured binding')
        args.update(extra)
        self.state,reply=money.reserve(self.state,**args)
        return reply
    def test_exhaustion_and_restart_retain_conservative_charge(self):
        self.assertTrue(self.reserve(60)['admitted'])
        self.state=deepcopy(self.state)
        self.assertFalse(self.reserve(41)['admitted'])
        run=self.state['coding_runs'][self.run]
        self.assertEqual(run['reserved_micros'],60)
        self.assertEqual((run['state'],run['reason']),('limit','monetary-budget'))
    def test_duplicate_currency_and_stale_operation_refused(self):
        attempt=uid();self.reserve(40,attempt_id=attempt)
        for changes in ({'attempt_id':attempt},{'currency':'EUR'},{'maximum_micros':True},{'maximum_micros':-1},{'operation_id':uid()}):
            with self.subTest(changes=changes), self.assertRaises(bots.Refused): self.reserve(1,**changes)
        self.assertEqual(self.state['coding_runs'][self.run]['reserved_micros'],40)
    def test_exact_limit_and_zero_price(self):
        self.assertTrue(self.reserve(100)['admitted'])
        self.assertTrue(self.reserve(0)['admitted'])
        self.assertFalse(self.reserve(1)['admitted'])
    def test_paused_worker_cannot_spend(self):
        self.state,_=loop.control(self.state,**self.auth,run_id=self.run,revision=self.state['coding_runs'][self.run]['revision'],action='pause',now=102)
        with self.assertRaises(bots.Refused):self.reserve(1)
    def test_invalid_budget_types(self):
        for value in ({'currency':'usd','limit_micros':10},{'currency':'USD','limit_micros':True},{'currency':'USD','limit_micros':-1}):
            with self.subTest(value=value), self.assertRaises(bots.Refused):money.validate(value)
