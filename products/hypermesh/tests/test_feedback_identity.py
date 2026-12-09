"""Offline contracts for enrolled-machine feedback identity."""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from hypermesh_service import feedback_identity as routes


class FeedbackIdentityTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.tenant, self.device, self.subject = uuid4(), uuid4(), uuid4()
        self.body = dict(version=1, device_id=str(self.device), request_id=str(uuid4()))
        self.runtime = AsyncMock(return_value=self.device)
        self.registration = AsyncMock(return_value={"owner_sub": str(self.subject)})
        self.patches = [
            patch.dict("os.environ", {"FEEDBACK_IDENTITY_ENABLED": "true"}),
            patch.object(routes, "runtime_identity", self.runtime),
            patch.object(routes, "registration", self.registration),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        app = FastAPI()
        app.include_router(routes.router, prefix="/api/v1")
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def request(self, token="hm_msi_test", body=None, tenant=None):
        return self.client.post("/api/v1/hypermesh/agent/feedback/identity",
            headers={"Authorization": "Bearer " + token, "X-Tenant-ID": tenant or str(self.tenant)},
            json=self.body if body is None else body)

    def test_current_canonical_owner_and_request_binding(self):
        response = self.request()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), dict(version=1, request_id=self.body["request_id"],
            tenant=str(self.tenant), device=str(self.device), subject=str(self.subject)))
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.runtime.assert_awaited_once()
        args = self.runtime.await_args.args
        self.assertEqual(args[1:], ("hm_msi_test", self.device))
        self.registration.assert_awaited_once_with(str(self.tenant), self.device)

    def test_disabled_without_touching_authority(self):
        for value in ("", "false", "TRUE", "1"):
            with patch.dict("os.environ", {"FEEDBACK_IDENTITY_ENABLED": value}):
                response = self.request()
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.headers["cache-control"], "no-store")
        self.runtime.assert_not_awaited()
        self.registration.assert_not_awaited()

    def test_other_credentials_and_zero_ids_refused(self):
        for token in ("", "hm_dev_bootstrap", "hm_crash_event", "user-jwt", "ingest-key"):
            self.assertEqual(self.request(token).status_code, 401)
        for field in ("device_id", "request_id"):
            self.assertEqual(self.request(body={**self.body, field: str(UUID(int=0))}).status_code, 401)
        self.runtime.assert_not_awaited()

    def test_client_cannot_supply_owner_or_tenant_in_body(self):
        for field in ("subject", "owner_sub", "tenant", "report", "consent"):
            self.assertEqual(self.request(body={**self.body, field: "untrusted"}).status_code, 422)
        self.runtime.assert_not_awaited()

    def test_tenant_checked_before_machine_lookup(self):
        self.assertEqual(self.request(tenant="invalid").status_code, 400)
        self.runtime.assert_not_awaited()

    def test_revocation_wrong_tenant_and_authority_outage_are_not_cached(self):
        from fastapi import HTTPException
        for status in (401, 403, 503):
            self.runtime.side_effect = HTTPException(status, "private upstream detail")
            response = self.request()
            self.assertEqual(response.status_code, status)
            self.assertNotIn("private upstream", response.text)
            self.assertEqual(response.headers["cache-control"], "no-store")
        self.registration.assert_not_awaited()
        self.runtime.side_effect = None
        self.assertEqual(self.request().status_code, 200)
        self.assertEqual(self.runtime.await_count, 4)

    def test_wrong_device_and_missing_owner_refused(self):
        self.runtime.return_value = uuid4()
        self.assertEqual(self.request().status_code, 403)
        self.registration.assert_not_awaited()
        self.runtime.return_value = self.device
        for owner in ("external-owner", None, str(UUID(int=0))):
            self.registration.return_value = {"owner_sub": owner}
            self.assertEqual(self.request().status_code, 403)
        self.registration.return_value = {}
        self.assertEqual(self.request().status_code, 403)

    def test_owner_lookup_is_fresh_and_crash_toggle_is_independent(self):
        with patch.dict("os.environ", {"CRASH_REGISTRATION_IDENTITY_ENABLED": "false"}):
            self.assertEqual(self.request().json()["subject"], str(self.subject))
            next_owner = uuid4()
            self.registration.return_value = {"owner_sub": str(next_owner)}
            self.assertEqual(self.request().json()["subject"], str(next_owner))
        self.assertEqual(self.runtime.await_count, 2)
        self.assertEqual(self.registration.await_count, 2)

    def test_grant_is_default_off_and_separate_from_identity(self):
        response = self.client.post("/api/v1/hypermesh/agent/feedback/grant", json=self.body)
        self.assertEqual(response.status_code, 503)
        self.runtime.assert_not_awaited()

    def test_grant_binds_fresh_identity_and_short_expiry(self):
        import base64
        import json
        import tempfile
        from pathlib import Path
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        key = Ed25519PrivateKey.generate()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "key.pem"
            path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            with patch.dict("os.environ", {"FEEDBACK_GRANTS_ENABLED": "true",
                    "FEEDBACK_GRANT_ISSUER": "https://plane.example.test",
                    "FEEDBACK_GRANT_PRIVATE_KEY_FILE": str(path)}):
                def call():
                    return self.client.post("/api/v1/hypermesh/agent/feedback/grant", json=self.body,
                        headers={"Authorization": "Bearer hm_msi_test", "X-Tenant-ID": str(self.tenant)})
                response = call()
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["cache-control"], "no-store")
                result = response.json()
                self.assertEqual(result["expires_in"], 60)
                self.assertTrue(result["grant"].startswith("hm_feedback_"))
                raw = result["grant"][len("hm_feedback_"):]
                header, payload, signature = raw.split(".")
                def decode(value): return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
                key.public_key().verify(decode(signature), (header + "." + payload).encode())
                claims = json.loads(decode(payload))
                self.assertEqual(claims["sub"], str(self.subject))
                self.assertEqual(claims["tenant_id"], str(self.tenant))
                self.assertEqual(claims["device_id"], str(self.device))
                self.assertEqual(claims["jti"], self.body["request_id"])
                self.assertEqual(claims["aud"], "hypermesh-feedback-v1")
                self.assertEqual(claims["token_use"], "native-feedback-v1")
                self.assertEqual(claims["exp"] - claims["iat"], 60)
                self.assertNotIn("hm_msi", json.dumps(claims))
                from fastapi import HTTPException
                self.runtime.side_effect = HTTPException(401, "revoked")
                self.assertEqual(call().status_code, 401)
                self.runtime.side_effect = None
                path.write_text("invalid key")
                self.assertEqual(call().status_code, 503)
                with patch.dict("os.environ", {"FEEDBACK_GRANT_ISSUER": "http://wrong.test"}):
                    self.assertEqual(call().status_code, 503)
