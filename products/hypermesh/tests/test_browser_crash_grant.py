"""Unit contracts for Portal-only session attestations."""
import base64
import hashlib
import hmac
import json
import time
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi import HTTPException, Request, Response
from pydantic import ValidationError
from hypermesh_service import browser_crash_grant as routes


class BrowserCrashGrantTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.tenant, self.device, self.owner, self.subject = [str(uuid4()) for _ in range(4)]
        self.issuer = 'https://identity.example/realm'
        self.request = Request({'type': 'http', 'headers': [], 'method': 'POST', 'path': '/'})
        self.body = dict(version=1, device_id=self.device, request_id=str(uuid4()), subject=self.subject,
                         issuer=self.issuer, session_sha256='a'*64, session_expires_at=int(time.time())+600,
                         action='report', command_sha256='b'*64)
        self.identity = AsyncMock(return_value=dict(version=1, tenant=self.tenant, device=self.device,
                                                   subject=self.owner, request_id=self.body['request_id']))
        self.env = dict(PORTAL_CRASH_GRANT_ENABLED='true', PORTAL_CRASH_GRANT_KEY='c'*64,
                        PORTAL_CRASH_BACKENDS=json.dumps([dict(tenant=self.tenant, device=self.device, issuer=self.issuer)]))
        self.patches = [patch.dict('os.environ', self.env), patch.object(routes, 'identity', self.identity)]
        for item in self.patches: item.start()
        self.addCleanup(lambda: [item.stop() for item in reversed(self.patches)])

    async def invoke(self, **changes):
        return await routes.browser_grant(routes.BrowserCrashGrantRequest(**(self.body | changes)), self.request, Response())

    async def test_exact_session_command_and_backend_are_bound(self):
        result = await self.invoke()
        encoded, signature = result['grant'].removeprefix('hm_web_crash_').split('.')
        self.assertEqual(signature, hmac.new(bytes.fromhex('c'*64), b'hypermesh-portal-crash-v1.'+encoded.encode(), hashlib.sha256).hexdigest())
        fact = json.loads(base64.urlsafe_b64decode(encoded+'='*(-len(encoded)%4)))
        self.assertEqual(fact['subject'], self.subject)
        self.assertEqual(fact['backend_subject'], self.owner)
        for key in ('issuer', 'session_sha256', 'action', 'command_sha256'):
            self.assertEqual(fact[key], self.body[key])
        self.assertEqual(fact['tenant'], self.tenant)
        self.assertEqual(fact['device'], self.device)
        self.assertEqual(fact['audience'], 'hypermesh-portal-crash-v1')
        self.assertEqual(fact['expires_at']-fact['issued_at'], 60)
        self.identity.assert_awaited_once()

    async def test_expiry_cannot_outlast_attested_session(self):
        expiry = int(time.time())+10
        result = await self.invoke(session_expires_at=expiry)
        encoded = result['grant'].removeprefix('hm_web_crash_').split('.')[0]
        self.assertEqual(json.loads(base64.urlsafe_b64decode(encoded+'='*(-len(encoded)%4)))['expires_at'], expiry)

    async def test_disabled_or_missing_key_has_no_identity_call(self):
        for override in ({'PORTAL_CRASH_GRANT_ENABLED':''}, {'PORTAL_CRASH_GRANT_KEY':''}):
            with patch.dict('os.environ', override):
                with self.assertRaises(HTTPException): await self.invoke()
        self.identity.assert_not_awaited()

    async def test_undeclared_backend_issuer_and_tenant_are_refused(self):
        for field in ('device', 'tenant', 'issuer'):
            row = dict(tenant=self.tenant, device=self.device, issuer=self.issuer)
            row[field] = str(uuid4()) if field != 'issuer' else 'https://another.example'
            with patch.dict('os.environ', {'PORTAL_CRASH_BACKENDS':json.dumps([row])}):
                with self.assertRaises(HTTPException): await self.invoke()

    async def test_revoked_enrollment_and_expired_session_refused(self):
        with self.assertRaises(HTTPException): await self.invoke(session_expires_at=0)
        self.identity.assert_not_awaited()
        self.identity.side_effect = HTTPException(401, 'revoked')
        with self.assertRaises(HTTPException): await self.invoke()

    def test_browser_cannot_supply_tenant_or_unbounded_command(self):
        for change in ({'tenant':self.tenant}, {'action':'delete'}, {'command_sha256':'raw private text'},
                       {'session_expires_at':True}, {'subject':'not-a-subject'}):
            with self.assertRaises(ValidationError): routes.BrowserCrashGrantRequest(**(self.body | change))

    def test_malformed_configuration_refuses_all_rows(self):
        good = dict(tenant=self.tenant, device=self.device, issuer=self.issuer)
        for config in ('', '{}', json.dumps([good, {'tenant':'*'}]), json.dumps([good]*65)):
            with patch.dict('os.environ', {'PORTAL_CRASH_BACKENDS':config}):
                self.assertFalse(routes.permitted_backend(self.tenant,self.device,self.issuer))
