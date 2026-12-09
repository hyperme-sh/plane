"""Phone route contracts: explicit SQL and owner/authority substitutes, no live services."""
import base64
from contextlib import asynccontextmanager
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
import uuid

from fastapi import HTTPException, Request, Response
from hypermesh_service import client_machines as api


class ClientMachineTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tid, self.uid = uuid.uuid4(), uuid.uuid4()
        self.who = {'tenant_id': str(self.tid), 'owner_id': str(self.uid), 'owner_sub': 'owner-sub'}
        self.body = api.Enrollment(request_id=uuid.uuid4(), device_id=uuid.uuid4(), platform='android',
            public_key=base64.b64encode(b'a'*32).decode(), wg_public_key=base64.b64encode(b'b'*32).decode())
        self.request = Request({'type':'http','headers':[(b'x-tenant-id', str(self.tid).encode())]})
        api._proof_hits.clear()
        self.rows = {}
        self.events = []
        outer = self
        class Session:
            async def execute(self, stmt, params):
                sql = str(stmt)
                key = (str(params['tenant']), str(params['device']))
                if sql.startswith('INSERT'):
                    outer.rows.setdefault(key, json.loads(params['state']))
                elif sql.startswith('UPDATE'):
                    outer.rows[key] = json.loads(params['state'])
                return SimpleNamespace(scalar_one_or_none=lambda: deepcopy(outer.rows.get(key)))
        @asynccontextmanager
        async def transaction(tid):
            before = deepcopy(self.rows)
            try:
                yield Session()
            except BaseException:
                self.rows = before
                raise
            else:
                self.events.append('commit')
        self.current = AsyncMock()
        self.authority = AsyncMock(side_effect=self.reply)
        self.patches = [patch.object(api, 'transaction', transaction),
            patch.object(api, 'owner', AsyncMock(return_value=self.who)),
            patch.object(api, 'current_owner', self.current),
            patch.object(api, 'authority', self.authority),
            patch.object(api, 'configured_authorities', return_value={'local': {}})]
        for item in self.patches: item.start()
        self.addCleanup(lambda: [item.stop() for item in reversed(self.patches)])

    async def reply(self, tid, operation, payload, **kwargs):
        self.events.append(operation)
        if operation == 'client-configuration':
            return {'authority_id':'local','control_plane_id':'local','client_policy':api.POLICY}
        if operation == 'client-revoke': return {'revoked':True}
        if operation == 'client-introspect': return {'active':True,'bound':True}
        return {'token_type':'Bearer','access_token':'hm_msi_fixture-secret','expires_in':600}

    def proof(self, **changes):
        values = dict(authority_id='local',control_plane_id='local',protocol_version=1,
            device_id=self.body.device_id,request_id=self.body.request_id,nonce='a'*64,
            public_key=self.body.public_key,issued_at=100,signature='x'*88)
        values.update(changes)
        return api.Proof(**values)

    async def enroll(self):
        return await api.enroll(self.request,self.body,Response())

    async def test_lost_enrollment_reply_is_idempotent_and_never_overwrites_keys(self):
        first = await self.enroll()
        assert first == await self.enroll()
        assert len(self.rows) == 1
        assert 'owner_sub' not in first
        changed = self.body.model_copy(update={'wg_public_key':base64.b64encode(b'c'*32).decode()})
        with self.assertRaises(HTTPException):
            await api.enroll(self.request,changed,Response())
        assert next(iter(self.rows.values()))['wg_public_key'] == self.body.wg_public_key
        self.who['owner_id'] = str(uuid.uuid4())
        with self.assertRaises(HTTPException): await self.enroll()

    async def test_bind_and_renew_recheck_owner_and_keep_credentials_out_of_state(self):
        await self.enroll()
        with self.assertRaises(HTTPException):
            await api.renew(self.request,self.proof(),Response())
        with self.assertRaises(HTTPException):
            await api.bind(self.request,self.proof(public_key=base64.b64encode(b'c'*32).decode()),Response())
        result = await api.bind(self.request,self.proof(),Response())
        assert result['access_token'] not in repr(self.rows)
        assert next(iter(self.rows.values()))['status'] == 'bound'
        await api.renew(self.request,self.proof(nonce='b'*64),Response())
        self.current.side_effect = HTTPException(403,'Owner revoked')
        self.authority.reset_mock()
        with self.assertRaises(HTTPException):
            await api.renew(self.request,self.proof(nonce='c'*64),Response())
        self.authority.assert_not_awaited()

    async def test_binding_wrong_tenant_request_authority_and_revocation(self):
        await self.enroll()
        for change in ({'request_id':uuid.uuid4()},{'authority_id':'foreign'}, {'control_plane_id':'foreign'}):
            with self.assertRaises(HTTPException):
                await api.bind(self.request,self.proof(**change),Response())
        foreign = Request({'type':'http','headers':[(b'x-tenant-id', str(uuid.uuid4()).encode())]})
        with self.assertRaises(HTTPException): await api.bind(foreign,self.proof(),Response())
        await api.bind(self.request,self.proof(),Response())
        async def failing(tid, operation, payload, **kwargs):
            if operation == 'client-revoke':
                assert next(iter(self.rows.values()))['status'] == 'revoked'
                assert self.events[-1] == 'commit'
                raise HTTPException(503,'Authority unavailable')
            return await self.reply(tid,operation,payload,**kwargs)
        self.authority.side_effect = failing
        with self.assertRaises(HTTPException):
            await api.revoke(self.request,self.body.device_id,Response())
        assert next(iter(self.rows.values()))['status'] == 'revoked'
        with self.assertRaises(HTTPException): await api.renew(self.request,self.proof(),Response())
        with self.assertRaises(HTTPException): await self.enroll()
        self.authority.side_effect = self.reply
        assert (await api.revoke(self.request,self.body.device_id,Response()))['revoked']

    async def test_inflight_revocation_wins_and_proof_limit_precedes_storage(self):
        await self.enroll()
        async def revoke_during_exchange(tid, operation, payload, **kwargs):
            if operation == 'client-bind':
                assert self.events[-1] == 'client-configuration'
                next(iter(self.rows.values()))['status'] = 'revoked'
            return await self.reply(tid, operation, payload, **kwargs)
        self.authority.side_effect = revoke_during_exchange
        with self.assertRaises(HTTPException) as denied:
            await api.bind(self.request, self.proof(), Response())
        assert denied.exception.status_code == 410
        assert next(iter(self.rows.values()))['status'] == 'revoked'
        with patch.object(api, '_proof_inflight', 8), patch.object(api, 'load', AsyncMock()) as load:
            with self.assertRaises(HTTPException) as limited:
                await api.bind(self.request, self.proof(), Response())
            assert limited.exception.status_code == 429
            load.assert_not_awaited()
        with patch.object(api, '_proof_hits', {}):
            for _ in range(60):
                async with api.proof_budget(self.request, self.tid): pass
            with self.assertRaises(HTTPException):
                async with api.proof_budget(self.request, uuid.uuid4()): pass
        assert api._proof_inflight == 0

    async def test_introspection_requires_internal_service_and_current_owner(self):
        await self.enroll()
        await api.bind(self.request,self.proof(),Response())
        body = api.Lookup(device_id=self.body.device_id,request_id=self.body.request_id,digest='a'*64)
        with patch.object(api,'request_has_internal_token',return_value=False):
            with self.assertRaises(HTTPException): await api.introspect(self.request,body,Response())
        with patch.object(api,'request_has_internal_token',return_value=True):
            assert (await api.introspect(self.request,body,Response()))['owner_id'] == str(self.uid)
            self.current.side_effect = HTTPException(403,'Owner changed')
            with self.assertRaises(HTTPException): await api.introspect(self.request,body,Response())

    async def test_incompatible_authority_never_creates_client(self):
        self.authority.return_value = {}
        self.authority.side_effect = None
        with self.assertRaises(HTTPException): await self.enroll()
        assert not self.rows


class ClientSessionTests(IsolatedAsyncioTestCase):
    async def test_existing_request_session_is_committed_without_opening_another(self):
        session = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())
        with patch.object(api, 'get_db_session', return_value=session), \
             patch.object(api, 'get_session_maker', side_effect=AssertionError('second connection')), \
             patch.object(api, 'set_current_tenant_id_guc', AsyncMock()):
            async with api.transaction(uuid.uuid4()) as actual:
                assert actual is session
            session.commit.assert_awaited_once()
            session.rollback.assert_not_awaited()
            with self.assertRaises(HTTPException):
                async with api.transaction(uuid.uuid4()):
                    raise HTTPException(403, 'Owner revoked')
            session.rollback.assert_awaited_once()


class CurrentClientOwnerTests(IsolatedAsyncioTestCase):
    async def test_client_owner_needs_current_membership_but_not_host_role(self):
        tid, uid, device = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        state = dict(tenant_id=str(tid), owner_id=str(uid), owner_sub='person', device_id=str(device))
        member = SimpleNamespace(id=uid, is_active=True, keycloak_sub='person', group_ids=(), host_group=False)
        with patch.object(api,'tenant_is_active',AsyncMock(return_value=True)), \
             patch.object(api,'load_host_member',AsyncMock(return_value=member)) as lookup, \
             patch.object(api,'subject_banned',AsyncMock(return_value=False)) as banned:
            await api.current_owner(None,state)
            lookup.assert_awaited_with(None,tid,keycloak_sub='person',all_groups=True)
            banned.assert_awaited_with(None,tid,users=[uid],groups=(),devices=[device])
            for changed in (SimpleNamespace(id=uid,is_active=False,keycloak_sub='person'),
                            SimpleNamespace(id=uuid.uuid4(),is_active=True,keycloak_sub='person'),
                            SimpleNamespace(id=uid,is_active=True,keycloak_sub='another'), None):
                lookup.return_value=changed
                with self.assertRaises(HTTPException): await api.current_owner(None,state)
            lookup.return_value=member
            banned.return_value=True
            with self.assertRaises(HTTPException): await api.current_owner(None,state)
