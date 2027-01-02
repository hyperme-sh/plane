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


class Grant:
    async def request(self, *, audience, scopes, request_id, deadline, send):
        assert audience == "acl"
        assert scopes == frozenset({"acl.squad.lookup"})
        assert request_id
        return await send("service-test", request_id)


class JournalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            'SQUAD_ACL_ORIGIN': 'https://acl.example',
            'SQUAD_ACL_TENANT': '00000000-0000-4000-8000-000000000001',
            'SQUAD_ACL_API_KEY': 'fixture',
            'SQUAD_S3RCH_ORIGIN': 'https://site.example',
        }))
        os.environ.pop('SQUAD_ACL_SCOPE', None)
        self.enterContext(patch.object(acl, "service_client", return_value=Grant()))
        self.client = self.enterContext(patch.object(acl.httpx, 'AsyncClient'))
        self.post = self.client.return_value.__aenter__.return_value.post
        self.snapshot = dict(completeThrough=101, audience='https://site.example', currentKey=fixture(3, 'a'*32)[0], rows=[])
        self.post.return_value = Mock(status_code=200, json=lambda: {'snapshot': self.snapshot})
        self.enterContext(patch.object(acl, 'verify_sea_signature', return_value=True))

    def grant(self, owner, forum):
        record = dict(v=1, principal=owner, agent='agent', audience=self.snapshot['audience'],
                      scopes=['forum:read'], nonce=enrollment_nonce_prefix(forum) + 'a' * 32,
                      issuedAt=100, expiresAt=150, sig='fixture')
        self.snapshot['rows'] = [dict(kind='delegation', record=record)]
        return delegation_id(record)

    async def test_named_forum_keeps_legacy_credential(self):
        os.environ['SQUAD_ACL_SCOPE'] = 'agents'
        wanted = self.grant('owner', 'named')
        with patch.object(acl, 'service_client') as service:
            await acl.load_delegation(wanted, forum_id='named', at=101)
            service.assert_not_called()
        self.post.assert_awaited_once_with(
            'https://acl.example/api/v1/acl/sociacl/delegations/agents/snapshot',
            json={'evaluatedAt': 101},
            headers={'X-Tenant-ID': os.environ['SQUAD_ACL_TENANT'], 'X-Api-Key': 'fixture',
                     'Content-Type': 'application/json'})
        os.environ.pop('SQUAD_ACL_API_KEY')
        with self.assertRaises(acl.SquadAclMisconfigured):
            await acl.load_delegation(wanted, forum_id='named', at=101)
        self.post.assert_awaited_once()

    async def test_owner_and_suffix_both_partition_reads(self):
        os.environ.pop('SQUAD_ACL_API_KEY')
        for seed, suffix in [(255, 'a'), (255, 'b'), (1, 'a')]:
            owner, forum, scope = fixture(seed, suffix * 32)
            wanted = self.grant(owner, forum)
            parsed = await acl.load_delegation(wanted, forum_id=forum, at=101)
            self.assertEqual(parsed.record['principal'], owner)
            self.post.assert_awaited_once_with(
                f'https://acl.example/internal/plane/{scope}/snapshot',
                json={'forum': forum, 'delegationId': wanted},
                headers={'X-Tenant-ID': os.environ['SQUAD_ACL_TENANT'], 'Authorization': 'Bearer service-test',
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

    async def test_only_acl_current_key_verifies_minted_grants(self):
        owner, forum, _ = fixture(1, 'b' * 32)
        wanted = self.grant(owner, forum)
        await acl.load_delegation(wanted, forum_id=forum, at=101)
        self.assertEqual(acl.verify_sea_signature.call_args.args[0], self.snapshot.pop('currentKey'))
        with self.assertRaises(acl.SquadAclMisconfigured):
            await acl.load_delegation(wanted, forum_id=forum, at=101)


class BrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_tenantless_browser_requires_bound_member(self):
        import time
        from types import SimpleNamespace
        from uuid import uuid4
        from hypermesh_service.squad_browser import browser_owner
        from hypermesh_service import self_use

        tenant, subject, member = (str(uuid4()) for _ in range(3))
        request = SimpleNamespace(state=SimpleNamespace(), method='POST',
            url=SimpleNamespace(path='/api/v1/hypermesh/squad/account-link/challenge'))
        key = fixture(1, 'a'*32)[0]
        claims = dict(azp='s3rch-web', typ='Bearer', aud=['s3rch-web'], scope='openid',
                      exp=int(time.time())+60, sub=subject, principal=key, currentKey=fixture(2, 'b'*32)[0])
        self.enterContext(patch.dict(os.environ, SQUAD_ACL_TENANT=tenant))
        validator = self.enterContext(patch('controlplane_identity.security.keycloak_jwt.get_keycloak_jwt_validator'))
        validator.return_value.validate = AsyncMock(return_value=claims)
        self.enterContext(patch.object(self_use, '_session'))
        active = self.enterContext(patch.object(self_use, '_active_member', return_value=SimpleNamespace(id=member)))
        result = await browser_owner(request, 'bearer', tenant)
        self.assertEqual(result, dict(tenant_id=tenant, owner_id=member))
        self.assertEqual(request.state.squad_principal, key)
        self.assertEqual(request.state.squad_signer, claims['currentKey'])
        self.assertNotEqual(request.state.squad_signer, key)
        for change in [dict(tenant_id=str(uuid4())), dict(azp='other'), dict(scope=''), dict(currentKey='')]:
            validator.return_value.validate.return_value = claims | change
            with self.assertRaises(HTTPException):
                await browser_owner(request, 'bearer', tenant)
        active.assert_awaited_once()
        request.url.path = '/api/v1/hypermesh/bots'
        with self.assertRaises(HTTPException):
            await browser_owner(request, 'bearer', tenant)

    async def test_configuration_errors_name_only_the_setting(self):
        from hypermesh_service import squad_account_link as link
        from hypermesh_service.squad_browser import browser_owner

        for name, operation in [('SQUAD_ACCOUNT_LINK_ISSUER', link._issuer),
                                ('SQUAD_ACCOUNT_LINK_SEED', link._signing_key)]:
            for value in ('', 'https://invalid.example/private'):
                with patch.dict(os.environ, {name: value}), self.assertRaises(HTTPException) as error:
                    operation()
                self.assertEqual(error.exception.status_code, 503)
                self.assertEqual(error.exception.detail, 'Missing or invalid ' + name)
        with patch.dict(os.environ, SQUAD_ACL_TENANT=''), self.assertRaises(HTTPException) as error:
            await browser_owner(None, 'bearer', 'unknown')
        self.assertEqual(error.exception.status_code, 503)
        self.assertIn('SQUAD_ACL_TENANT', error.exception.detail)
