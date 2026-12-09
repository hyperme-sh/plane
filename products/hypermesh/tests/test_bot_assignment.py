"""Unit contracts for scoped bot assignment transitions; no network or host IO."""
import json
import unittest
import uuid
from hypermesh_service import bot_assignment as b


def uid():
    return str(uuid.uuid4())


class BotAssignmentTests(unittest.TestCase):
    def setUp(self):
        self.tenant, self.owner, self.session, self.assignment, self.connection = [uid() for _ in range(5)]
        self.secret = 'hm_bot_' + 'a' * 64
        self.auth = dict(tenant_id=self.tenant, owner_id=self.owner)
        self.state = b.enroll(bot_id=uid(), **self.auth, secret=self.secret,
                              mode='interactive', platform='linux', capabilities=['desktop'], now=100)
        self.state = b.assign(self.state, **self.auth, session_id=self.session,
                              assignment_id=self.assignment, expires_at=200, now=100)
        self.task = dict(task_id=uid(), assignment_id=self.assignment, session_id=self.session,
                         capability='desktop', payload={'action': 'view'})

    def ready(self):
        state = b.control(self.state, **self.auth, action='resume', now=101)
        state = b.heartbeat(state, secret=self.secret, connection_id=self.connection, local_consent=True, now=101)
        return b.heartbeat(state, secret=self.secret, connection_id=self.connection, local_consent=True, now=102)

    def queued(self):
        return b.dispatch(self.ready(), **self.auth, **self.task, now=103)

    def claim(self, state, now=104):
        return b.claim(state, secret=self.secret, connection_id=self.connection, now=now)

    def test_owner_tenant_and_machine_credentials_are_isolated(self):
        for auth in (dict(tenant_id=uid(), owner_id=self.owner), dict(tenant_id=self.tenant, owner_id=uid())):
            with self.assertRaises(b.Refused):
                b.dispatch(self.state, **auth, **self.task, now=101)
        for secret in ('hm_dev_' + 'a' * 64, 'hm_bot_' + 'b' * 64):
            with self.assertRaises(b.Refused):
                b.heartbeat(self.state, secret=secret, connection_id=self.connection, local_consent=True, now=101)

    def test_remote_resume_cannot_supply_local_consent(self):
        state = b.control(self.state, **self.auth, action='resume', now=101)
        state = b.heartbeat(state, secret=self.secret, connection_id=self.connection, local_consent=True, now=102)
        state = b.dispatch(state, **self.auth, **self.task, now=103)
        self.assertIsNone(self.claim(state)[1])
        self.assertFalse(state['local_consent'])
        state = b.heartbeat(state, secret=self.secret, connection_id=self.connection, local_consent=True, now=104)
        self.assertIsNotNone(self.claim(state, 105)[1])
        state = b.heartbeat(state, secret=self.secret, connection_id=self.connection, local_consent=False, now=105)
        self.assertIsNone(self.claim(state, 106)[1])

    def test_duplicate_dispatch_and_claim_never_repeat_action(self):
        state = self.queued()
        duplicate = b.dispatch(state, **self.auth, **self.task, now=104)
        self.assertEqual(state, duplicate)
        delivered, task = self.claim(state)
        self.assertEqual(task['id'], self.task['task_id'])
        self.assertIsNone(self.claim(delivered, 105)[1])
        changed = dict(self.task, payload={'action': 'click'})
        with self.assertRaises(b.Refused):
            b.dispatch(state, **self.auth, **changed, now=104)
        self.assertEqual(state['tasks'][task['id']]['status'], 'queued')

    def test_reconnect_makes_unacknowledged_action_unknown(self):
        state, task = self.claim(self.queued())
        connection = uid()
        state = b.heartbeat(state, secret=self.secret, connection_id=connection, local_consent=True, now=105)
        self.assertEqual(state['tasks'][task['id']]['status'], 'unknown')
        self.assertFalse(state['local_consent'])
        with self.assertRaises(b.Refused):
            b.finish(state, secret=self.secret, connection_id=self.connection, task_id=task['id'], status='completed', now=106)

    def test_expiry_refuses_dispatch_and_late_completion(self):
        with self.assertRaises(b.Refused):
            b.dispatch(self.state, **self.auth, **self.task, now=200)
        state, task = self.claim(self.queued())
        with self.assertRaises(b.Refused):
            b.finish(state, secret=self.secret, connection_id=self.connection, task_id=task['id'], status='completed', now=200)
        status = b.public_status(state, now=200)
        self.assertEqual(status['tasks'][0]['status'], 'unknown')
        self.assertEqual(status['desired'], 'paused')
        self.assertFalse(status['online'])

    def test_revocation_is_irreversible(self):
        state = b.control(self.queued(), **self.auth, action='revoke', now=104)
        self.assertEqual(next(iter(state['tasks'].values()))['status'], 'cancelled')
        with self.assertRaises(b.Refused):
            self.claim(state, 105)
        with self.assertRaises(b.Refused):
            b.control(state, **self.auth, action='resume', now=105)

    def test_task_requires_exact_assignment_and_session(self):
        for key in ('session_id', 'assignment_id'):
            with self.assertRaises(b.Refused):
                b.dispatch(self.state, **self.auth, **dict(self.task, **{key: uid()}), now=101)
        with self.assertRaises(b.Refused):
            b.dispatch(self.state, **self.auth, **dict(self.task, capability='shell'), now=101)

    def test_cancel_delivered_requires_acknowledgment(self):
        state, task = self.claim(self.queued())
        state = b.cancel(state, **self.auth, task_id=task['id'], now=105)
        self.assertEqual(state['tasks'][task['id']]['status'], 'delivered')
        self.assertTrue(state['tasks'][task['id']]['cancel_requested'])
        self.assertEqual(state['desired'], 'paused')
        state = b.finish(state, secret=self.secret, connection_id=self.connection, task_id=task['id'], status='cancelled', now=106)
        again = b.finish(state, secret=self.secret, connection_id=self.connection, task_id=task['id'], status='cancelled', now=107)
        self.assertEqual(again['tasks'][task['id']]['status'], 'cancelled')

    def test_offline_bot_cannot_claim(self):
        self.assertIsNone(self.claim(self.queued(), now=117)[1])
        with self.assertRaises(b.Refused):
            b.heartbeat(self.ready(), secret=self.secret, connection_id=self.connection, local_consent=True, now=101)

    def test_reassign_refuses_active_task_and_cancels_queue(self):
        state, _ = self.claim(self.queued())
        args = dict(self.auth, session_id=uid(), assignment_id=uid(), expires_at=180, now=105)
        with self.assertRaises(b.Refused):
            b.assign(state, **args)
        state = b.assign(self.queued(), **args)
        self.assertEqual(next(iter(state['tasks'].values()))['status'], 'cancelled')
        self.assertFalse(state['local_consent'])
        self.assertEqual(state['desired'], 'paused')

    def test_bounded_payload_history_and_finite_time(self):
        for payload in ({'v': float('nan')}, {'v': 'x' * 65537}, []):
            with self.assertRaises(b.Refused):
                b.dispatch(self.state, **self.auth, **dict(self.task, payload=payload), now=101)
        for now in (float('nan'), float('inf'), -1, True):
            with self.assertRaises(b.Refused):
                b.public_status(self.state, now=now)
        state = self.queued()
        state['tasks'] = {uid(): dict(next(iter(state['tasks'].values()))) for _ in range(b.MAX_TASKS)}
        with self.assertRaises(b.Refused):
            b.dispatch(state, **self.auth, **self.task, now=104)

    def test_public_view_excludes_credential_and_task_payload(self):
        state = self.queued()
        restored = json.loads(json.dumps(state))
        status = b.public_status(restored, now=104)
        self.assertNotIn('credential_hash', status)
        self.assertNotIn('payload', status['tasks'][0])
        self.assertEqual(status['tasks'][0]['id'], self.task['task_id'])
        self.assertEqual(status['assignment']['session_id'], self.session)
        self.assertTrue(status['online'])

    def test_heartbeat_gap_requires_fresh_consent_and_does_not_replay(self):
        state, task = self.claim(self.queued())
        state = b.heartbeat(state, secret=self.secret, connection_id=self.connection, local_consent=True, now=120)
        self.assertFalse(state['local_consent'])
        self.assertEqual(state['tasks'][task['id']]['status'], 'unknown')

    def test_assignment_id_cannot_be_reused_after_an_intermediate_assignment(self):
        state = b.assign(self.state, **self.auth, session_id=uid(), assignment_id=uid(), expires_at=180, now=101)
        with self.assertRaises(b.Refused):
            b.assign(state, **self.auth, session_id=self.session, assignment_id=self.assignment, expires_at=180, now=102)

    def test_completion_after_heartbeat_expiry_is_refused(self):
        state, task = self.claim(self.queued())
        with self.assertRaises(b.Refused):
            b.finish(state, secret=self.secret, connection_id=self.connection,
                     task_id=task['id'], status='completed', now=117)
        self.assertEqual(b.public_status(state, now=117)['tasks'][0]['status'], 'unknown')

    def test_noncanonical_connection_claim_can_complete(self):
        state, task = b.claim(self.queued(), secret=self.secret, connection_id=self.connection.upper(), now=104)
        self.assertEqual(task['connection_id'], self.connection)
        state = b.finish(state, secret=self.secret, connection_id=self.connection.upper(),
                         task_id=task['id'], status='completed', now=105)
        self.assertEqual(state['tasks'][task['id']]['status'], 'completed')

    def test_duplicate_json_booleans_and_numbers_are_distinct(self):
        for original, changed in ((True, 1), (False, 0), (1, 1.0)):
            task = dict(self.task, payload={'nested': [original]})
            state = b.dispatch(self.ready(), **self.auth, **task, now=103)
            with self.assertRaises(b.Refused):
                b.dispatch(state, **self.auth, **dict(task, payload={'nested': [changed]}), now=104)

    def test_container_also_requires_explicit_local_policy(self):
        state = self.queued()
        state.update(mode='container', local_consent=False)
        self.assertIsNone(self.claim(state)[1])


if __name__ == '__main__':
    unittest.main()

class RecreationTests(unittest.TestCase):
    def setUp(self):
        self.auth = dict(tenant_id=uid(), owner_id=uid())
        self.source = b.enroll(bot_id=uid(), **self.auth, secret='hm_bot_'+'a'*64,
                              mode='container', platform='linux', capabilities=['desktop'], now=100)
        self.source = b.assign(self.source, **self.auth, session_id=uid(), assignment_id=uid(), expires_at=200, now=100)
        self.args = dict(**self.auth, operation_id=uid(), action='clone', bot_id=uid(),
                         secret='hm_bot_'+'b'*64, session_id=uid(), assignment_id=uid(), now=101)

    def test_new_identity_has_no_source_token_tasks_or_execution_authority(self):
        parent, child = b.recreate(self.source, **self.args)
        self.assertNotEqual(child['bot_id'], self.source['bot_id'])
        self.assertNotEqual(child['credential_hash'], self.source['credential_hash'])
        self.assertEqual(child['desired'], 'paused')
        self.assertFalse(child['local_consent'])
        self.assertIsNone(child['connection_id'])
        self.assertEqual(child['tasks'], {})
        self.assertEqual(child['assignment']['expires_at'], 200)
        self.assertNotEqual(child['assignment']['session_id'], self.source['assignment']['session_id'])
        self.assertEqual(parent['assignment'], self.source['assignment'])
        self.assertNotIn('recreations', b.public_status(parent, now=101))
        with self.assertRaises(b.Refused): b.recreate(parent, **self.args)
        with self.assertRaises(b.Refused): b.agent(child, secret='hm_bot_'+'a'*64)

    def test_restore_requires_stopped_source_and_current_grant(self):
        args = dict(self.args, action='restore')
        with self.assertRaises(b.Refused): b.recreate(self.source, **args)
        stopped = b.control(self.source, **self.auth, action='stop', now=101)
        b.recreate(stopped, **args)
        revoked = b.control(stopped, **self.auth, action='revoke', now=101)
        with self.assertRaises(b.Refused): b.recreate(revoked, **args)
        with self.assertRaises(b.Refused): b.recreate(stopped, **dict(args, now=200))
        with self.assertRaises(b.Refused): b.recreate(stopped, **dict(args, owner_id=uid()))
        with self.assertRaises(b.Refused): b.recreate(stopped, **dict(args, tenant_id=uid()))
