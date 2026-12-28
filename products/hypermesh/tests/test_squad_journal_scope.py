"""Plane selects the same journal as the static Squad creator."""
import base64
import hashlib
import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException

from hypermesh_service import squad_acl as acl
from hypermesh_service import squad_forum_gate as gate
from hypermesh_service.squad_sociacl import delegation_id, enrollment_nonce_prefix


def fixture(seed, suffix):
    x = bytes([seed]) * 48
    y = bytes(range(48))
    owner = '.'.join(base64.urlsafe_b64encode(part).decode() for part in (x, y))
    forum = f'forum_p_{x.hex()}{y.hex()}_{suffix}'
    scope = f'squad_{hashlib.sha256(owner.encode()).hexdigest()}_{suffix}'
    return owner, forum, scope


class JournalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            'SQUAD_ACL_ORIGIN': 'https://acl.example',
            'SQUAD_ACL_TENANT': '00000000-0000-4000-8000-000000000001',
            'SQUAD_ACL_API_KEY': 'fixture',
            'SQUAD_S3RCH_ORIGIN': 'https://site.example',
        }))
        os.environ.pop('SQUAD_ACL_SCOPE', None)
        self.client = self.enterContext(patch.object(acl.httpx, 'AsyncClient'))
        self.post = self.client.return_value.__aenter__.return_value.post
        self.snapshot = dict(completeThrough=101, audience='https://site.example', rows=[])
        self.post.return_value = Mock(status_code=200, json=lambda: {'snapshot': self.snapshot})
        self.enterContext(patch.object(acl, 'verify_sea_signature', return_value=True))

    def grant(self, owner, forum):
        record = dict(v=1, principal=owner, agent='agent', audience=self.snapshot['audience'],
                      scopes=['forum:read'], nonce=enrollment_nonce_prefix(forum) + 'a' * 32,
                      issuedAt=100, expiresAt=150, sig='fixture')
        self.snapshot['rows'] = [dict(kind='delegation', record=record)]
        return delegation_id(record)

    async def test_owner_and_suffix_both_partition_reads(self):
        for seed, suffix in [(255, 'a'), (255, 'b'), (1, 'a')]:
            owner, forum, scope = fixture(seed, suffix * 32)
            wanted = self.grant(owner, forum)
            parsed = await acl.load_delegation(wanted, forum_id=forum, at=101)
            self.assertEqual(parsed.record['principal'], owner)
            self.post.assert_awaited_once_with(
                f'https://acl.example/api/v1/acl/sociacl/agent-authority/{scope}/snapshot',
                json={'forum': forum, 'delegationId': wanted},
                headers={'X-Tenant-ID': os.environ['SQUAD_ACL_TENANT'], 'X-Api-Key': 'fixture',
                         'Content-Type': 'application/json'})
            self.post.reset_mock()

    async def test_gate_forwards_forum_and_rejects_another_owner(self):
        _, forum, _ = fixture(1, 'b' * 32)
        other, _, _ = fixture(2, 'b' * 32)
        wanted = self.grant(other, forum)
        with patch.object(acl, 'time') as clock, self.assertRaises(HTTPException) as error:
            clock.time.return_value = 101
            await gate.require_squad_forum_admission(
                AsyncMock(), tenant_id='tenant', owner_id='owner', bot_id='bot', forum_id=forum,
                delegation_id=wanted, agent_principal='agent', owner_control=True, bot_state={})
        self.assertEqual(error.exception.detail['code'], 'squad_delegation_wrong_forum')
        self.post.assert_awaited_once()

    async def test_legacy_setting_never_overrides_minted_journal_or_retries(self):
        os.environ['SQUAD_ACL_SCOPE'] = 'agents'
        owner, forum, scope = fixture(1, 'b' * 32)
        self.assertEqual(acl._journal('forum-fixture'), ('agents', None))
        self.post.return_value.status_code = 503
        with self.assertRaises(acl.SquadAclMisconfigured):
            await acl.load_delegation(self.grant(owner, forum), forum_id=forum, at=101)
        self.post.assert_awaited_once()
        self.assertIn('/' + scope + '/', self.post.await_args.args[0])

    async def test_invalid_minted_ids_do_not_reach_acl(self):
        os.environ['SQUAD_ACL_SCOPE'] = 'agents'
        _, forum, _ = fixture(1, 'b' * 32)
        for bad in (forum[:-1], forum + '/snapshot', forum.replace('b', 'B'), 'forum_p_short'):
            with self.assertRaises(HTTPException) as error:
                await acl.load_delegation('a' * 64, forum_id=bad, at=101)
            self.assertEqual(error.exception.status_code, 403)
        self.client.assert_not_called()

    async def test_revocation_in_selected_journal_denies(self):
        owner, forum, _ = fixture(1, 'b' * 32)
        wanted = self.grant(owner, forum)
        self.snapshot['rows'].append(dict(kind='revocation', record=dict(
            v=1, principal=owner, delegationId=wanted, issuedAt=101, sig='fixture')))
        with self.assertRaises(HTTPException) as error:
            await acl.load_delegation(wanted, forum_id=forum, at=101)
        self.assertEqual(error.exception.detail['code'], 'squad_delegation_revoked')

    async def test_minted_refusal_is_denial_and_conflict_is_unavailable(self):
        owner, forum, _ = fixture(1, 'b' * 32)
        wanted = self.grant(owner, forum)
        self.post.return_value.status_code = 403
        with self.assertRaises(HTTPException) as error:
            await acl.load_delegation(wanted, forum_id=forum, at=101)
        self.assertEqual(error.exception.status_code, 403)
        self.assertEqual(error.exception.detail['code'], 'squad_delegation_missing')
        self.post.return_value.status_code = 409
        with self.assertRaises(acl.SquadAclMisconfigured):
            await acl.load_delegation(wanted, forum_id=forum, at=101)

    async def test_only_minted_journals_accept_adjacent_seconds(self):
        owner, forum, _ = fixture(1, 'b' * 32)
        wanted = self.grant(owner, forum)
        for through in (100, 102):
            self.snapshot['completeThrough'] = through
            parsed = await acl.load_delegation(wanted, forum_id=forum, at=101)
            self.assertEqual(parsed.delegation_id, wanted)
        os.environ['SQUAD_ACL_SCOPE'] = 'agents'
        with self.assertRaises(acl.SquadAclMisconfigured):
            await acl.load_delegation(wanted, forum_id='forum-fixture', at=101)
        for through in (99, 103, None, '101', 101.0):
            self.snapshot['completeThrough'] = through
            with self.assertRaises(acl.SquadAclMisconfigured):
                await acl.load_delegation(wanted, forum_id=forum, at=101)
