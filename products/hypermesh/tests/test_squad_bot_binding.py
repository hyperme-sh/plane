"""Bot binding signing bytes and owner SEA checks."""
import base64
import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

from cryptography.hazmat.primitives.asymmetric.ec import ECDSA, SECP384R1, generate_private_key
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from fastapi import HTTPException

from hypermesh_service.squad_bot_binding import upsert_binding
from hypermesh_service.squad_sociacl import bot_binding_signing_bytes, verify_sea_signature


def _sea_keypair():
    priv = generate_private_key(SECP384R1())
    nums = priv.public_key().public_numbers()
    x = base64.urlsafe_b64encode(nums.x.to_bytes(48, 'big')).decode().rstrip('=')
    y = base64.urlsafe_b64encode(nums.y.to_bytes(48, 'big')).decode().rstrip('=')
    return priv, f'{x}.{y}'


def _sign(priv, message: bytes) -> str:
    sig = priv.sign(message, ECDSA(hashes.SHA384()))
    r, s = decode_dss_signature(sig)
    return base64.urlsafe_b64encode(r.to_bytes(48, 'big') + s.to_bytes(48, 'big')).decode().rstrip('=')


class BotBindingTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_sea_is_part_of_signing_bytes(self):
        owner_priv, owner_pub = _sea_keypair()
        _, other_pub = _sea_keypair()
        issued_at = 100
        owner_bytes = bot_binding_signing_bytes(
            tenant_id='00000000-0000-0000-0000-000000000001',
            forum_id='forum-a', bot_id='00000000-0000-0000-0000-000000000002',
            owner_sea_pubkey=owner_pub,
            agent_pubkey='A' * 64 + '.' + 'B' * 64,
            issued_at=issued_at,
        )
        other_bytes = bot_binding_signing_bytes(
            tenant_id='00000000-0000-0000-0000-000000000001',
            forum_id='forum-a', bot_id='00000000-0000-0000-0000-000000000002',
            owner_sea_pubkey=other_pub,
            agent_pubkey='A' * 64 + '.' + 'B' * 64,
            issued_at=issued_at,
        )
        self.assertNotEqual(owner_bytes, other_bytes)
        wire = _sign(owner_priv, owner_bytes)
        self.assertTrue(verify_sea_signature(owner_pub, wire, owner_bytes))
        self.assertFalse(verify_sea_signature(other_pub, wire, owner_bytes))

    async def test_binding_refuses_when_link_owner_differs(self):
        owner_priv, owner_pub = _sea_keypair()
        session = AsyncMock()
        session.scalar.return_value = None
        session.execute = AsyncMock()
        link = {
            'owner_id': '00000000-0000-0000-0000-000000000099',
            'sea_pubkey': owner_pub,
            'revoked_at': None,
        }
        with patch('hypermesh_service.squad_bot_binding.active_link_for_sea', AsyncMock(return_value=link)):
            with self.assertRaises(HTTPException) as refused:
                await upsert_binding(
                    session, tenant_id='00000000-0000-0000-0000-000000000001',
                    owner_id='00000000-0000-0000-0000-000000000010',
                    owner_sea=owner_pub,
                    forum_id='forum-a', bot_id='00000000-0000-0000-0000-000000000002',
                    agent_pubkey='C' * 64 + '.' + 'D' * 64,
                    issued_at=100,
                    signature=_sign(owner_priv, bot_binding_signing_bytes(
                        tenant_id='00000000-0000-0000-0000-000000000001',
                        forum_id='forum-a', bot_id='00000000-0000-0000-0000-000000000002',
                        owner_sea_pubkey=owner_pub,
                        agent_pubkey='C' * 64 + '.' + 'D' * 64,
                        issued_at=100,
                    )),
                )
            self.assertEqual(refused.exception.detail['code'], 'squad_account_link_wrong_account')

    async def test_only_bot_owner_can_replace_binding(self):
        private_key, owner_sea = _sea_keypair()
        owner_id = '00000000-0000-0000-0000-000000000010'
        tenant_id = '00000000-0000-0000-0000-000000000001'
        bot_id = '00000000-0000-0000-0000-000000000002'
        scope = dict(tenant_id=tenant_id, forum_id='forum-a', bot_id=bot_id,
                     agent_pubkey='C' * 64 + '.' + 'D' * 64, issued_at=100)
        signature = _sign(private_key, bot_binding_signing_bytes(**scope, owner_sea_pubkey=owner_sea))
        link = {
            'owner_id': owner_id, 'sea_pubkey': owner_sea, 'revoked_at': None,
            'linked_at': datetime.fromtimestamp(101, UTC),
        }
        session = AsyncMock()

        with (patch('hypermesh_service.squad_bot_binding.active_link_for_sea', AsyncMock(return_value=link)),
              patch('hypermesh_service.squad_bot_binding.time.time', return_value=100)):
            with self.assertRaises(HTTPException) as refused:
                await upsert_binding(session, **scope, owner_id=owner_id, owner_sea=owner_sea, signature=signature)
            self.assertEqual(refused.exception.status_code, 409)
            session.scalar.assert_not_awaited()
            session.execute.assert_not_awaited()

            link['linked_at'] = datetime.fromtimestamp(99, UTC)
            session.scalar.return_value = None
            with self.assertRaises(HTTPException) as refused:
                await upsert_binding(session, **scope, owner_id=owner_id, owner_sea=owner_sea, signature=signature)
            self.assertEqual(refused.exception.detail['code'], 'squad_resource_owner_mismatch')
            session.scalar.assert_awaited_once()
            query, parameters = session.scalar.await_args.args
            self.assertIn('owner_id = :owner', str(query))
            self.assertEqual(parameters, {'tenant': tenant_id, 'bot': bot_id, 'owner': owner_id})
            session.execute.assert_not_awaited()

            active_binding = '00000000-0000-0000-0000-000000000005'
            session.scalar.side_effect = [1, active_binding]
            result = await upsert_binding(session, **scope, owner_id=owner_id, owner_sea=owner_sea, signature=signature)
            revoke, insert = session.execute.await_args_list
            self.assertEqual(revoke.args[1]['id'], active_binding)
            self.assertEqual(insert.args[1]['binding'], result['binding_id'])


class RotatedGrantTests(unittest.TestCase):
    def test_current_signer_preserves_principal(self):
        from hypermesh_service import squad_acl as acl

        _, owner = _sea_keypair()
        _, agent = _sea_keypair()
        private, successor = _sea_keypair()
        site = 'https://test.s3r.ch'
        record = dict(v=1, principal=owner, agent=agent, audience=site,
                      scopes=['forum:read'], nonce='a'*64, issuedAt=100, expiresAt=150)
        record['sig'] = _sign(private, acl.agent_delegation_bytes(record))
        row = dict(kind='delegation', record=record)
        self.assertIsNone(acl._parse_delegation_row(row, site, 101, owner))
        grant = acl._parse_delegation_row(row, site, 101, successor)
        self.assertEqual(grant.record['principal'], owner)
        revoked = dict(v=1, principal=owner, delegationId=grant.delegation_id, issuedAt=102)
        revoked['sig'] = _sign(private, acl._revocation_bytes(revoked))
        rows = [row, dict(kind='revocation', record=revoked)]
        self.assertTrue(acl._delegation_revoked(rows, grant.delegation_id, owner, 102, successor))
        self.assertFalse(acl._delegation_revoked(rows, grant.delegation_id, owner, 102, owner))
