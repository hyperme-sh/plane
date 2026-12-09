"""Contract tests for Squad forum admission refusals."""
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from hypermesh_service.squad_forum_gate import require_squad_forum_admission
from hypermesh_service.squad_sociacl import ParsedDelegation


class ForumGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_publication_checks_expiry_at_the_end_and_returns_the_owner(self):
        from hypermesh_service import squad_forum_gate as gate
        from hypermesh_service.squad_sociacl import enrollment_nonce_prefix

        delegation = ParsedDelegation(record={
            'principal': 'Ox.Oy', 'agent': 'Ax.Ay', 'expiresAt': 103,
            'nonce': enrollment_nonce_prefix('forum') + '0' * 32,
        }, delegation_id='a' * 64)
        tenant = '00000000-0000-0000-0000-000000000001'
        owner = '00000000-0000-0000-0000-000000000002'
        fields = dict(tenant_id=tenant, owner_id=owner, bot_id='00000000-0000-0000-0000-000000000003',
                      forum_id='forum', delegation_id=delegation.delegation_id, agent_principal='Ax.Ay',
                      owner_control=False, bot_state={'tenant_id': tenant, 'owner_id': owner}, recheck_expiry=True)
        with (patch.object(gate, 'load_delegation', AsyncMock(return_value=delegation)),
              patch.object(gate, 'active_link_for_sea', AsyncMock(return_value={'owner_id': owner})),
              patch.object(gate, 'require_binding', AsyncMock()),
              patch.object(gate, 'time') as clock):
            clock.time.side_effect = [102, 103]
            self.assertEqual(await require_squad_forum_admission(AsyncMock(), **fields), 'Ox.Oy')
            with self.assertRaises(HTTPException) as refused:
                await require_squad_forum_admission(AsyncMock(), **fields)
            self.assertEqual(refused.exception.detail['code'], 'squad_delegation_expired')

    async def test_missing_account_link_refused(self):
        from hypermesh_service.squad_sociacl import enrollment_nonce_prefix
        delegation = ParsedDelegation(record={
            'principal': 'Ox.Oy', 'agent': 'Ax.Ay',
            'nonce': enrollment_nonce_prefix('forum') + ('0' * 32),
        }, delegation_id='a' * 64)
        with patch('hypermesh_service.squad_forum_gate.load_delegation', AsyncMock(return_value=delegation)), patch(
                'hypermesh_service.squad_forum_gate.active_link_for_sea', AsyncMock(return_value=None)):
            with self.assertRaises(HTTPException) as refused:
                await require_squad_forum_admission(
                    AsyncMock(), tenant_id='00000000-0000-0000-0000-000000000001',
                    owner_id='00000000-0000-0000-0000-000000000002', bot_id='00000000-0000-0000-0000-000000000003',
                    forum_id='forum', delegation_id='a' * 64, agent_principal='Ax.Ay',                     owner_control=False,
                    bot_state={
                        'tenant_id': '00000000-0000-0000-0000-0000000000aa',
                        'owner_id': '00000000-0000-0000-0000-0000000000bb',
                    },
                )
            self.assertEqual(refused.exception.detail['code'], 'squad_account_link_missing')


if __name__ == '__main__':
    unittest.main()
