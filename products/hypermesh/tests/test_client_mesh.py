"""Owner and server-grant boundaries with mocked authority and gateway."""
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
import base64
import uuid

from fastapi import HTTPException, Response

from hypermesh_service import client_mesh as api


class ClientMeshTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.device, self.request_id, self.tid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        self.body = api.MeshBody(device_id=self.device, request_id=self.request_id,
                                 access_token="hm_msi_" + str(self.device) + "." + "a" * 43)
        self.who = {"tenant_id": str(self.tid), "owner_id": "owner", "owner_sub": "subject"}
        self.state = {**self.who, "device_id": str(self.device), "request_id": str(self.request_id),
                      "status": "bound", "authority_id": "authority", "control_plane_id": "plane",
                      "wg_public_key": "enrolled-public-key"}
        self.peer = {"tenant_id": str(self.tid), "device_id": str(self.device),
                     "request_id": str(self.request_id), "gateway_id": "gateway",
                     "wg_public_key": "enrolled-public-key", "expires_at": 1060,
                     "address": "10.90.0.2/32", "server_public_key": base64.b64encode(b"s" * 32).decode(),
                     "endpoint": "gateway.example:51821", "allowed_ips": ["10.77.0.9/32"],
                     "conductor_origin": "https://10.77.0.9:9443", "grant": "must-not-leak"}
        @asynccontextmanager
        async def transaction(*args): yield object()
        self.remote = AsyncMock(return_value=self.peer)
        self.authority = AsyncMock(return_value={"grant": "server-only-grant", "gateway_id": "gateway", "expires_at": 1060})
        self.load = AsyncMock(side_effect=lambda *args, **kw: dict(self.state))
        self.owner_check = AsyncMock()
        patches = [patch.object(api.clients, "owner", AsyncMock(return_value=self.who)),
                   patch.object(api.clients, "transaction", transaction),
                   patch.object(api.clients, "proof_budget", transaction),
                   patch.object(api.clients, "load", self.load),
                   patch.object(api.clients, "current_owner", self.owner_check),
                   patch.object(api.clients, "authority", self.authority),
                   patch.object(api, "gateway", self.remote),
                   patch.object(api, "configuration", return_value={"gateway_id": "gateway"}),
                   patch.object(api.time, "time", lambda: 1000)]
        for p in patches: p.start()
        self.addCleanup(lambda: [p.stop() for p in reversed(patches)])

    async def test_enrolled_key_and_hashed_credential_only_reach_authority(self):
        result = await api.provision(None, self.body, Response())
        payload = self.authority.call_args.args[2]
        assert payload["wg_public_key"] == self.state["wg_public_key"]
        assert self.body.access_token not in str(payload)
        assert len(payload["digest"]) == 64
        assert "grant" not in result and result["address"] == "10.90.0.2/32"
        assert self.owner_check.await_count == 3

    async def test_revoked_or_other_owner_never_requests_grant(self):
        for key, value in (("status", "revoked"), ("owner_id", "other")):
            old = self.state[key]; self.state[key] = value
            with self.assertRaises(HTTPException): await api.provision(None, self.body, Response())
            self.state[key] = old
        self.authority.assert_not_awaited()
        self.remote.assert_not_awaited()

    async def test_revocation_during_grant_prevents_gateway(self):
        async def grant(*args, **kw):
            self.state["status"] = "revoked"
            return {"grant": "grant", "gateway_id": "gateway", "expires_at": 1060}
        self.authority.side_effect = grant
        with self.assertRaises(HTTPException): await api.provision(None, self.body, Response())
        self.remote.assert_not_awaited()

    async def test_revocation_during_gateway_removes_peer(self):
        async def gateway(config, state, operation, payload):
            if not operation: self.state["status"] = "revoked"
            return self.peer
        self.remote.side_effect = gateway
        with self.assertRaises(HTTPException): await api.provision(None, self.body, Response())
        assert self.remote.call_args.args[2] == "/remove"

    async def test_wrong_gateway_binding_is_removed(self):
        self.peer["wg_public_key"] = "other-key"
        with self.assertRaises(HTTPException): await api.provision(None, self.body, Response())
        assert self.remote.call_args.args[2] == "/remove"
        assert self.remote.call_args.args[3]["grant"] == "server-only-grant"

    async def test_expiration_during_final_owner_check_is_refused(self):
        calls = 0
        async def current(*args):
            nonlocal calls
            calls += 1
            if calls == 3:
                api.time.time = lambda: 1060
        self.owner_check.side_effect = current
        with self.assertRaises(HTTPException): await api.provision(None, self.body, Response())
        assert self.remote.call_args.args[2] == "/remove"

    async def test_wide_route_or_missing_public_field_is_removed(self):
        self.peer["allowed_ips"] = ["0.0.0.0/0"]
        with self.assertRaises(HTTPException): await api.provision(None, self.body, Response())
        assert self.remote.call_args.args[2] == "/remove"
        self.peer["allowed_ips"] = ["10.77.0.9/32"]
        del self.peer["server_public_key"]
        with self.assertRaises(HTTPException): await api.provision(None, self.body, Response())
        assert self.remote.call_args.args[2] == "/remove"
