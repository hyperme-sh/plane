"""Machine identity is durable; access and every proof are short lived."""

import base64
import hashlib
import secrets
import uuid
from types import SimpleNamespace
import pytest
from fastapi import HTTPException
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from hypermesh_service import machine_identity as mi
from hypermesh_service import host_onboarding as ho

NOW = 1791400000


def pub(key):
    return base64.b64encode(
        key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    ).decode()


def proof(key, tid, *, now=NOW, next_key=None, device=None, request=None):
    body = mi.Proof(
        authority_id="local",
        control_plane_id="local",
        protocol_version=1,
        device_id=device or uuid.uuid4(),
        request_id=request or uuid.uuid4(),
        nonce=secrets.token_hex(32),
        public_key=pub(key),
        issued_at=now,
        signature="A" * 88,
        next_public_key=pub(next_key) if next_key else "",
    )
    body.signature = base64.b64encode(
        key.sign(
            "\n".join(
                (
                    "hypermesh-machine-identity-v1",
                    str(tid),
                    str(body.device_id),
                    str(body.request_id),
                    body.authority_id,
                    body.control_plane_id,
                    body.public_key,
                    str(body.issued_at),
                    body.nonce,
                    body.next_public_key,
                )
            ).encode()
        )
    ).decode()
    return body


@pytest.mark.asyncio
async def test_bound_identity_rejects_legacy_and_revocation_still_applies(monkeypatch, owner_bans):
    key = Ed25519PrivateKey.generate()
    tid = uuid.uuid4()
    body = proof(key, tid)
    body = proof(key, tid, now=int(__import__("time").time()))
    state = {"bound": True}
    reply = {"access_token": "hm_msi_test"}

    async def allowed(*args):
        return True

    monkeypatch.setattr(mi, "access_allowed", allowed)
    device = SimpleNamespace(
        id=body.device_id,
        archived_at=None,
        enrolled=True,
        role="host",
        host_type="model",
    )
    registration = SimpleNamespace(id=body.request_id, machine_identity=state)
    active = True

    class Session:
        async def execute(self, stmt):
            return SimpleNamespace(
                one_or_none=lambda: (device, registration, "class")
            )

        async def scalar(self, stmt, params=None):
            if "to_regclass" in str(stmt):
                return params["name"]
            if "tenants" in str(stmt):
                return active
            raise AssertionError(str(stmt))

    monkeypatch.setattr(ho, "snapshot", lambda *args: {"ok": True})
    session = Session()
    with pytest.raises(HTTPException) as fail:
        await ho.authenticated_snapshot(session, tid, "legacy-digest", body)
    assert fail.value.status_code == 401
    _, result = await ho.authenticated_snapshot(
        session, tid, mi.token_digest(reply["access_token"]), body
    )
    assert result["ok"]
    device.enrolled = False
    with pytest.raises(HTTPException) as fail:
        await ho.authenticated_snapshot(
            session, tid, mi.token_digest(reply["access_token"]), body
        )
    assert fail.value.status_code == 410
    device.enrolled = True
    active = False
    with pytest.raises(HTTPException) as fail:
        await ho.authenticated_snapshot(
            session, tid, mi.token_digest(reply["access_token"]), body
        )
    assert fail.value.status_code == 403
    active = True
    owner_bans.add((tid, "device", device.id))
    with pytest.raises(HTTPException) as fail:
        await ho.authenticated_snapshot(
            session, tid, mi.token_digest(reply["access_token"]), body
        )
    assert fail.value.status_code == 403


@pytest.mark.asyncio
async def test_authority_registry_fail_closed_and_isolated(monkeypatch):
    import httpx

    monkeypatch.setenv(
        "AIUDITOR_IDENTITY_AUTHORITIES",
        '{"a":{"url":"https://a.test","token":"secret-a"},"b":{"url":"https://b.test","token":"secret-b"}}',
    )
    monkeypatch.setenv("HYPERMESH_CONTROL_PLANE_ID", "plane-a")
    calls = []

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["follow_redirects"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, headers, json):
            calls.append((url, headers, json))
            return httpx.Response(
                200, json={"active": True}, request=httpx.Request("POST", url)
            )

    monkeypatch.setattr(mi.httpx, "AsyncClient", Client)
    tid = uuid.uuid4()
    await mi.authority(tid, "introspect", {}, authority_id="b")
    assert calls[0][0] == "https://b.test/api/v1/aiuditor/machine/introspect"
    assert calls[0][1]["X-Internal-Token"] == "secret-b"
    assert calls[0][1]["X-Control-Plane-ID"] == "plane-a"
    with pytest.raises(HTTPException) as error:
        await mi.authority(tid, "token", {"authority_id": "https://untrusted.invalid"})
    assert error.value.status_code == 403 and len(calls) == 1


@pytest.mark.asyncio
async def test_valid_peer_token_survives_other_authority_outage(monkeypatch):
    monkeypatch.setattr(
        mi, "configured_authorities", lambda: {"offline": {}, "live": {}}
    )

    async def call(*args, authority_id=None):
        if authority_id == "offline":
            raise HTTPException(503, "unavailable")
        return {"active": True}

    monkeypatch.setattr(mi, "authority", call)
    assert await mi.access_allowed(uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), "a" * 64)


class RecordingSession:
    def __init__(self):
        self.calls = []

    async def execute(self, *args, **kwargs):
        self.calls.append("tenant")

    async def commit(self):
        self.calls.append("commit")

    async def rollback(self):
        self.calls.append("rollback")


async def test_identity_routes_reuse_the_request_session(monkeypatch):
    from controlplane_tenancy.db_session import reset_db_session, set_db_session
    from hypermesh_service import onboarding_certification as cert

    def second_session():
        raise AssertionError("opened a second pooled session")

    monkeypatch.setattr(cert, "get_session_maker", second_session)
    session = RecordingSession()
    token = set_db_session(session)
    try:
        async with mi.identity_session(uuid.uuid4(), write=True) as used:
            assert used is session
        assert session.calls == ["tenant", "commit", "tenant"]
        session.calls.clear()
        with pytest.raises(HTTPException):
            async with mi.identity_session(uuid.uuid4(), write=True):
                raise HTTPException(401)
        assert session.calls == ["tenant", "rollback"]
        session.calls.clear()
        # Read-only device auth leaves the caller's transaction alone.
        with pytest.raises(HTTPException):
            async with mi.identity_session(uuid.uuid4(), write=False):
                raise HTTPException(401)
        assert session.calls == ["tenant"]
    finally:
        reset_db_session(token)


async def test_remote_authority_needs_a_public_renewal_url(monkeypatch):
    import httpx
    from fastapi import FastAPI

    monkeypatch.setenv("AIUDITOR_ID", "here")
    monkeypatch.setenv(
        "AIUDITOR_IDENTITY_AUTHORITIES",
        '{"here":{"url":"https://here.test","token":"placeholder-here"},'
        '"remote":{"url":"https://remote.test","token":"placeholder-remote"},'
        '"listed":{"url":"https://listed.test","token":"placeholder-listed",'
        '"public_url":"https://listed.example"}}',
    )
    monkeypatch.setenv("HYPERMESH_CONTROL_PLANE_ID", "plane-a")
    asked = []

    async def authority(tid, operation, payload, *, authority_id=None):
        asked.append(authority_id)
        return {"authority_id": authority_id, "control_plane_id": "plane-a"}

    monkeypatch.setattr(mi, "authority", authority)
    app = FastAPI()
    app.include_router(mi.router, prefix="/api/v1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://plane.test"
    ) as client:

        async def probe(name):
            return await client.get(
                "/api/v1/hypermesh/agent/identity/configuration",
                params={"authority_id": name},
                headers={"X-Tenant-ID": str(uuid.uuid4())},
            )

        local = await probe("here")
        assert local.status_code == 200, local.text
        assert local.json()["renewal_url"] == "/api/v1/aiuditor/machine/renew"
        listed = await probe("listed")
        assert listed.json()["renewal_url"] == "https://listed.example/api/v1/aiuditor/machine/renew"
        remote = await probe("remote")
        assert remote.status_code == 503
        assert asked == ["here", "listed"]


async def test_rejected_machine_tokens_are_bounded_per_host(monkeypatch):
    monkeypatch.setattr(mi, "_misses", {})
    monkeypatch.setattr(mi, "_inflight", {})
    calls = []

    async def introspect(tenant_id, device_id, request_id, digest):
        calls.append(device_id)
        return False

    monkeypatch.setattr(mi, "introspect_everywhere", introspect)
    tid, host, other = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    for _ in range(mi.MISS_LIMIT):
        assert await mi.access_allowed(tid, host, host, "0" * 64) is False
    with pytest.raises(HTTPException) as error:
        await mi.access_allowed(tid, host, host, "0" * 64)
    assert error.value.status_code == 429
    assert len(calls) == mi.MISS_LIMIT
    # Another host keeps its own budget.
    assert await mi.access_allowed(tid, other, other, "0" * 64) is False
    monkeypatch.setattr(mi.time, "monotonic", lambda: 10**9)
    assert await mi.access_allowed(tid, host, host, "0" * 64) is False



async def test_rejected_machine_tokens_are_bounded_per_tenant(monkeypatch):
    monkeypatch.setattr(mi, "_misses", {})
    monkeypatch.setattr(mi, "_inflight", {})
    calls = []

    async def introspect(tenant_id, device_id, request_id, digest):
        calls.append(device_id)
        return False

    monkeypatch.setattr(mi, "introspect_everywhere", introspect)
    tid = uuid.uuid4()
    # Fresh hosts each stay under their own budget, but share the tenant's.
    for _ in range(mi.TENANT_MISS_LIMIT):
        host = uuid.uuid4()
        assert await mi.access_allowed(tid, host, host, "0" * 64) is False
    host = uuid.uuid4()
    with pytest.raises(HTTPException) as error:
        await mi.access_allowed(tid, host, host, "0" * 64)
    assert error.value.status_code == 429
    assert len(calls) == mi.TENANT_MISS_LIMIT
    # Another tenant is unaffected.
    other = uuid.uuid4()
    assert await mi.access_allowed(uuid.uuid4(), other, other, "0" * 64) is False


async def test_concurrent_machine_token_checks_are_capped(monkeypatch):
    monkeypatch.setattr(mi, "_misses", {})
    monkeypatch.setattr(mi, "_inflight", {(): mi.GLOBAL_INFLIGHT_LIMIT})

    async def introspect(tenant_id, device_id, request_id, digest):
        raise AssertionError("fan-out past the process-wide cap")

    monkeypatch.setattr(mi, "introspect_everywhere", introspect)
    host = uuid.uuid4()
    with pytest.raises(HTTPException) as error:
        await mi.access_allowed(uuid.uuid4(), host, host, "0" * 64)
    assert error.value.status_code == 429


@pytest.mark.asyncio
async def test_local_authority_recovers_for_discovery_and_host_checks(monkeypatch):
    import httpx
    from fastapi import FastAPI

    monkeypatch.setenv("AIUDITOR_ID", "local")
    monkeypatch.setenv("HYPERMESH_CONTROL_PLANE_ID", "local")
    monkeypatch.setenv(
        "AIUDITOR_IDENTITY_AUTHORITIES",
        '{"local":{"url":"https://authority.test","token":"fixture"}}',
    )
    monkeypatch.setattr(mi, "_inflight", {})
    monkeypatch.setattr(mi, "_misses", {})
    tenant = uuid.uuid4()
    check = (tenant, uuid.uuid4(), uuid.uuid4(), "a" * 64)
    available = False

    async def reply(self, url, *, headers, json):
        assert headers["X-Tenant-ID"] == str(tenant)
        request = httpx.Request("POST", url)
        if not available:
            raise httpx.ConnectError("authority restarting", request=request)
        result = {
            "/api/v1/aiuditor/machine/configuration": {
                "authority_id": "local", "control_plane_id": "local",
            },
            "/api/v1/aiuditor/machine/introspect": {"active": True},
        }[request.url.path]
        return httpx.Response(200, json=result, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "post", reply)
    app = FastAPI()
    app.include_router(mi.router, prefix="/api/v1")
    path = "/api/v1/hypermesh/agent/identity/configuration?authority_id="
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://plane.test",
        headers={"X-Tenant-ID": str(tenant)},
    ) as client:
        assert (await client.get(path)).status_code == 503
        with pytest.raises(HTTPException) as error:
            await mi.access_allowed(*check)
        assert error.value.status_code == 503
        assert not mi._inflight and not mi._misses

        available = True
        recovered = await client.get(path)
        assert recovered.status_code == 200
        assert recovered.json()["renewal_url"] == "/api/v1/aiuditor/machine/renew"
        assert await mi.access_allowed(*check)
