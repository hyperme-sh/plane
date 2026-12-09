"""Offline registration identity contracts."""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4
from fastapi import HTTPException, Request, Response
from hypermesh_service import crash_identity as routes


class CrashIdentityTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.tenant, self.device, self.subject = uuid4(), uuid4(), uuid4()
        self.body = routes.IdentityRequest(version=1, device_id=self.device, request_id=uuid4())
        self.runtime = AsyncMock(return_value=self.device)
        self.registration = AsyncMock(return_value={'owner_sub': str(self.subject)})
        self.patches = [patch.dict('os.environ', {'CRASH_REGISTRATION_IDENTITY_ENABLED': 'true'}),
                        patch.object(routes, 'runtime_identity', self.runtime),
                        patch.object(routes, 'registration', self.registration)]
        for p in self.patches: p.start()
        self.addCleanup(lambda: [p.stop() for p in reversed(self.patches)])
    def request(self, token='hm_msi_test'):
        return Request({'type':'http','method':'POST','path':'/api/v1/hypermesh/agent/crashes/identity',
                        'headers':[(b'authorization', ('Bearer '+token).encode()),
                                   (b'x-tenant-id', str(self.tenant).encode())]})
    async def test_current_owner_scope_and_nonce_only(self):
        response = Response()
        result = await routes.identity(self.body, self.request(), response)
        self.assertEqual(result, {'version':1,'request_id':str(self.body.request_id),
                                 'tenant':str(self.tenant),'device':str(self.device),'subject':str(self.subject)})
        self.runtime.assert_awaited_once()
        self.registration.assert_awaited_once_with(str(self.tenant),self.device)
        self.assertEqual(response.headers['cache-control'],'no-store')
    async def test_default_disabled(self):
        with patch.dict('os.environ', {'CRASH_REGISTRATION_IDENTITY_ENABLED':'false'}):
            with self.assertRaises(HTTPException): await routes.identity(self.body,self.request(),Response())
        self.runtime.assert_not_awaited()
    async def test_bootstrap_user_and_ingest_keys_refused(self):
        for token in ('user','hm_dev_key','Sentry key'):
            with self.assertRaises(HTTPException): await routes.identity(self.body,self.request(token),Response())
        self.runtime.assert_not_awaited()
    async def test_revocation_and_wrong_device_fail_closed(self):
        self.runtime.side_effect = HTTPException(401,'revoked')
        with self.assertRaises(HTTPException): await routes.identity(self.body,self.request(),Response())
        self.registration.assert_not_awaited()
        self.runtime.side_effect = None
        self.runtime.return_value = uuid4()
        with self.assertRaises(HTTPException): await routes.identity(self.body,self.request(),Response())
        self.registration.assert_not_awaited()
    async def test_noncanonical_owner_cannot_be_inferred_from_client(self):
        self.registration.return_value = {'owner_sub':'external-owner'}
        with self.assertRaises(HTTPException): await routes.identity(self.body,self.request(),Response())

    async def test_grant_is_crash_only_and_binds_exact_capture(self):
        import base64, hashlib, hmac, json
        from datetime import datetime, timezone
        import time
        body=routes.GrantRequest(**self.body.model_dump(),event_id=uuid4().hex,
            captured_at=datetime.fromtimestamp(int(time.time())-60,timezone.utc).isoformat().replace('+00:00','Z'),payload_sha256='a'*64)
        with patch.dict('os.environ',{'CRASH_REGISTRATION_GRANT_KEY':'b'*64}):
            result=await routes.grant(body,self.request(),Response())
        token=result['grant'];self.assertTrue(token.startswith('hm_crash_'))
        encoded,signature=token[len('hm_crash_'):].split('.')
        self.assertEqual(signature,hmac.new(bytes.fromhex('b'*64),b'hypermesh-crash-registration-v1.'+encoded.encode(),hashlib.sha256).hexdigest())
        fact=json.loads(base64.urlsafe_b64decode(encoded+'='*(-len(encoded)%4)))
        self.assertEqual(fact['subject'],str(self.subject))
        self.assertEqual(fact['payload_sha256'],body.payload_sha256)
        self.assertEqual(fact['event_id'],body.event_id)
        self.assertEqual(fact['expires_at']-fact['issued_at'],60)
        with self.assertRaises(HTTPException):await routes.identity(self.body,self.request(token),Response())
    async def test_grant_requires_key_and_valid_capture(self):
        body=routes.GrantRequest(**self.body.model_dump(),event_id='0'*32,captured_at='invalid',payload_sha256='a'*64)
        with patch.dict('os.environ',{'CRASH_REGISTRATION_GRANT_KEY':''}):
            with self.assertRaises(HTTPException):await routes.grant(body,self.request(),Response())
        with patch.dict('os.environ',{'CRASH_REGISTRATION_GRANT_KEY':'b'*64}):
            with self.assertRaises(HTTPException):await routes.grant(body,self.request(),Response())
        self.runtime.assert_not_awaited()
