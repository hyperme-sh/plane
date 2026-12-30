"""Onboarding identity, isolation, read-only state and compatibility contract."""
from __future__ import annotations

import base64
import hashlib
import secrets
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service import host_onboarding as onboarding

BASE = "/api/v1/hypermesh/agent/onboarding/check"


@pytest.fixture
def identity():
    secret = "hm_dev_" + secrets.token_urlsafe(24)
    public = base64.b64encode(secrets.token_bytes(32)).decode()
    device = SimpleNamespace(
        id=uuid.uuid4(), tenant_id=uuid.uuid4(), host_org_id=uuid.uuid4(),
        host_name="reported-host", class_id="agx-large", wg_public_key=public,
        device_secret_hash=hashlib.sha256(secret.encode()).hexdigest(),
        path_a={"intake_result": "pending"}, path_b_state="uncertified",
        sell_state="paused", last_heartbeat_at=None,
        last_uptime_s=None, loaded_instance_state="none", loaded_catalog_id=None, lab=False,
        archived_at=None, enrolled=True, role="host", host_type="model",
    )
    registration = SimpleNamespace(
        id=uuid.uuid4(), tenant_id=device.tenant_id, device_id=device.id,
        host_org_id=device.host_org_id, state="completed",
        request={"wg_public_key": public, "host_name": device.host_name,
                 "class_id": device.class_id, "device_secret_hash": device.device_secret_hash},
    )
    body = {"protocol_version": 1, "request_id": str(registration.id),
            "device_id": str(device.id), "nonce": secrets.token_hex(32)}
    return SimpleNamespace(secret=secret, device=device, registration=registration,
                           body=body, active=True, banned=None, class_id=uuid.uuid4(),
                           sessions=0, sql=[], fail=False, fail_commit=False, commits=0,
                           rollbacks=0, after_probe=None)


@pytest.fixture
async def plane(identity, monkeypatch):
    class Session:
        pending = None
        async def __aenter__(self):
            identity.sessions += 1
            return self

        async def __aexit__(self, *_):
            pass

        async def execute(self, stmt):
            if identity.fail:
                raise SQLAlchemyError("private database details")
            compiled = stmt.compile(dialect=postgresql.dialect())
            sql = str(compiled)
            identity.sql.append(sql)
            if sql.startswith("UPDATE"):
                assert "hypermesh_devices" in sql
                assignments = sql.split(" SET ", 1)[1].split(" WHERE ", 1)[0]
                assert set(part.split("=")[0].strip() for part in assignments.split(",")) == {
                    "last_heartbeat_at", "last_uptime_s"}
                assert "hypermesh_devices.id =" in sql and "hypermesh_devices.tenant_id =" in sql
                assert identity.device.id in compiled.params.values()
                assert identity.device.tenant_id in compiled.params.values()
                self.pending = {key: compiled.params[key] for key in ("last_heartbeat_at", "last_uptime_s")}
                return SimpleNamespace()
            # Assert the actual SQL statement carries every authority predicate.
            where = sql.split("WHERE ", 1)[1]
            for field in ("hypermesh_devices.tenant_id", "hypermesh_devices.id",
                          "hypermesh_devices.device_secret_hash",
                          "hypermesh_host_registrations.id", "hypermesh_host_registrations.state"):
                assert field + " =" in where
            values = list(compiled.params.values())
            match = all(value in values for value in (
                identity.device.tenant_id, identity.device.id,
                identity.device.device_secret_hash, identity.registration.id, "completed",
            ))
            row = (identity.device, identity.registration, identity.class_id)
            return SimpleNamespace(one_or_none=lambda: row if match else None)

        async def commit(self):
            if identity.fail_commit:
                raise SQLAlchemyError("private commit failure")
            identity.commits += 1
            if self.pending:
                for key, value in self.pending.items():
                    setattr(identity.device, key, value)
                self.pending = None

        async def rollback(self):
            identity.rollbacks += 1
            self.pending = None

        async def scalar(self, stmt, params=None):
            if "to_regclass" in str(stmt):
                return params["name"]
            sql = str(stmt.compile(dialect=postgresql.dialect()))
            if "tenants" in sql:
                identity.sql.append(sql)
                return identity.active
            raise AssertionError(sql)

    async def guc(session, tid):
        assert isinstance(tid, uuid.UUID)

    async def ban_decision(session, tenant_id, *, devices):
        assert tenant_id == identity.device.tenant_id
        assert devices == (identity.device.id,)
        return identity.banned

    monkeypatch.setattr(onboarding, "get_session_maker", lambda: Session)
    monkeypatch.setattr(onboarding, "set_current_tenant_id_guc", guc)
    monkeypatch.setattr(onboarding, "subject_banned", ban_decision)
    app = FastAPI()
    identity.app = app
    app.include_router(onboarding.router, prefix="/api/v1")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="https://plane.test") as client:
        yield client


def headers(identity):
    return {"Authorization": "Bearer " + identity.secret,
            "X-Tenant-ID": str(identity.device.tenant_id)}


async def test_check_proves_identity_without_mutating_liveness_or_activation(plane, identity):
    original = vars(identity.device).copy()
    for _ in range(2):
        res = await plane.post(BASE, headers=headers(identity), json=identity.body)
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["protocol"] == onboarding.PROTOCOL and data["protocol_version"] == 1
        assert data["nonce"] == identity.body["nonce"]
        assert data["device_id"] == str(identity.device.id)
        assert data["request_id"] == str(identity.registration.id)
        assert data["tenant_id"] == str(identity.device.tenant_id)
        assert data["key_fingerprint"] == hashlib.sha256(
            base64.b64decode(identity.device.wg_public_key)).hexdigest()
        assert data["path_a_state"] == "pending" and data["path_b_state"] == "uncertified"
        assert data["last_heartbeat_at"] is None
        assert not data["activation_allowed"] and not data["selling_allowed"]
        assert not data["tunnel_verified"]
        assert data["aiuditor_program_state"] == "unconfigured"
        assert "aiuditor_program_v1" in data["capabilities"]
        assert res.headers["cache-control"] == "no-store"
        for private in (identity.secret, identity.device.device_secret_hash,
                        identity.device.wg_public_key, str(identity.device.host_org_id)):
            assert private not in res.text
        identity.body["nonce"] = secrets.token_hex(32)
    assert identity.sessions == 2  # no stale per-process identity cache
    assert vars(identity.device) == original


@pytest.mark.parametrize("kind", ["missing", "jwt", "site", "wrong-secret", "tenant", "device", "request"])
async def test_other_credentials_or_claimed_identities_are_refused(plane, identity, kind):
    hdr, body = headers(identity), dict(identity.body)
    if kind == "missing":
        hdr.pop("Authorization")
    elif kind == "jwt":
        hdr["Authorization"] = "Bearer raw.keycloak.jwt"
    elif kind == "site":
        hdr["Authorization"] = "Bearer hm_site_" + secrets.token_urlsafe(24)
    elif kind == "wrong-secret":
        hdr["Authorization"] = "Bearer hm_dev_" + secrets.token_urlsafe(24)
    elif kind == "tenant":
        hdr["X-Tenant-ID"] = str(uuid.uuid4())
    else:
        body[kind + "_id"] = str(uuid.uuid4())
    res = await plane.post(BASE, headers=hdr, json=body)
    assert res.status_code == 401
    if kind in ("missing", "jwt", "site"):
        assert identity.sessions == 0


@pytest.mark.parametrize("kind,status", [
    ("inactive", 403), ("archived", 410), ("unenrolled", 410),
    ("banned", 403), ("role", 403), ("host-type", 403), ("database", 503),
])
async def test_live_revocations_and_failures_are_not_cached(plane, identity, kind, status):
    assert (await plane.post(BASE, headers=headers(identity), json=identity.body)).status_code == 200
    if kind == "inactive":
        identity.active = False
    elif kind == "archived":
        identity.device.archived_at = datetime.now(UTC)
    elif kind == "unenrolled":
        identity.device.enrolled = False
    elif kind == "banned":
        identity.banned = uuid.uuid4()
    elif kind == "role":
        identity.device.role = "plane"
    elif kind == "host-type":
        identity.device.host_type = "supervisor"
    else:
        identity.fail = True
    res = await plane.post(BASE, headers=headers(identity), json=identity.body)
    assert res.status_code == status
    assert "private database details" not in res.text


@pytest.mark.parametrize("field,value", [
    ("wg_public_key", base64.b64encode(bytes(range(32))).decode()),
    ("host_org_id", uuid.uuid4()), ("host_name", "another-host"),
    ("class_id", "another-class"), ("device_secret_hash", "ab" * 32),
])
def test_registration_binding_change_cannot_be_accepted(identity, field, value):
    setattr(identity.device, field, value)
    with pytest.raises(HTTPException) as exc:
        onboarding.snapshot(identity.device, identity.registration, True,
                            onboarding.OnboardingCheck.model_validate(identity.body))
    assert exc.value.status_code == 409


async def test_heartbeat_name_casing_preserves_original_registration_receipt(plane, identity):
    registered_name = identity.registration.request["host_name"].upper()
    identity.registration.request["host_name"] = registered_name
    identity.device.host_name = registered_name.lower()

    response = await plane.post(BASE, headers=headers(identity), json=identity.body)

    assert response.status_code == 200
    assert response.json()["host_name"] == registered_name
    assert response.json()["device_id"] == str(identity.device.id)


async def test_positive_cert_state_still_does_not_authorize_activation(plane, identity):
    identity.device.path_a = {"intake_result": "accepted"}
    identity.device.path_b_state = "green"
    identity.device.sell_state = "selling"
    identity.device.owner_close_requested_at = datetime.now(UTC)
    identity.device.last_heartbeat_at = datetime.now(UTC)
    identity.class_id = None
    res = await plane.post(BASE, headers=headers(identity), json=identity.body)
    assert res.status_code == 200
    data = res.json()
    assert data["path_a_state"] == "accepted" and data["path_b_state"] == "green"
    assert data["sell_state"] == "draining" and not data["class_available"]
    assert data["last_heartbeat_at"] is not None
    assert not data["activation_allowed"] and not data["selling_allowed"]


@pytest.mark.parametrize("change", [
    {"protocol_version": 2}, {"nonce": "short"}, {"nonce": "ab" * 33},
    {"device_secret": "private"}, {"request_id": "not-a-uuid"},
])
def test_protocol_shape_is_strict(identity, change):
    with pytest.raises(ValidationError):
        onboarding.OnboardingCheck.model_validate({**identity.body, **change})


def test_app_mounts_onboarding():
    from hypermesh_service.app import create_app
    paths = set(create_app(enable_db_middleware=False).openapi()["paths"])
    assert BASE in paths


@pytest.mark.parametrize("random_bytes", [24, 32, 48, 96])
async def test_all_supported_entropy_lengths_use_the_stored_digest(plane, identity, random_bytes):
    identity.secret = "hm_dev_" + secrets.token_urlsafe(random_bytes)
    digest = hashlib.sha256(identity.secret.encode()).hexdigest()
    identity.device.device_secret_hash = digest
    identity.registration.request["device_secret_hash"] = digest
    res = await plane.post(BASE, headers=headers(identity), json=identity.body)
    assert res.status_code == 200, res.text
    assert identity.secret not in res.text and digest not in res.text


@pytest.mark.parametrize("status,want", [(200,"ready"),(401,"unauthorized"),(503,"unavailable")])
async def test_authenticated_route_probes_configured_service_after_device_auth(plane, identity, status, want):
    from hypermesh_service.program_client import HttpProgramClient
    calls = []
    def handler(request):
        calls.append(request)
        assert request.headers["x-tenant-id"] == str(identity.device.tenant_id)
        assert request.headers["x-internal-token"] == "private-program-token"
        assert "authorization" not in request.headers
        assert request.url.params["_onboarding_nonce"] == identity.body["nonce"]
        if request.url.path.endswith("/meta"):
            return httpx.Response(200, json={"role":"global","writer":"market"})
        assert request.url.params["class_id"] == identity.device.class_id
        return httpx.Response(status, json=[{
            "id":str(uuid.uuid4()), "tenant_id":str(identity.device.tenant_id),
            "class_id":identity.device.class_id,"pack_id":"pack-v1","catalog_id":"llama-3.1-8b-q4",
        }])
    identity.app.state.program_client = HttpProgramClient(
        "http://aiuditor.test",internal_token="private-program-token",
        transport=httpx.MockTransport(handler))
    original = vars(identity.device).copy()
    response = await plane.post(BASE,headers=headers(identity),json=identity.body)
    assert response.status_code == 200
    assert response.json()["aiuditor_program_state"] == want
    assert len(calls) == 2 and vars(identity.device) == original
    assert "private-program-token" not in response.text
    calls.clear()
    bad = {**headers(identity),"Authorization":"Bearer hm_dev_" + secrets.token_urlsafe(24)}
    assert (await plane.post(BASE,headers=bad,json=identity.body)).status_code == 401
    assert not calls


async def test_local_fallback_is_not_an_authenticated_program(plane, identity):
    from hypermesh_service.program_client import LocalProgramClient
    program = LocalProgramClient()
    identity.app.state.program_client = program
    res = await plane.post(BASE,headers=headers(identity),json=identity.body)
    assert res.json()["aiuditor_program_state"] == "unconfigured"
    assert not program.suite_calls


HEARTBEAT = "/api/v1/hypermesh/agent/onboarding/heartbeat"


def ready_program(identity, status="ready"):
    # Use the real client type boundary without replacing device authentication.
    from hypermesh_service.program_client import HttpProgramClient
    class Program(HttpProgramClient):
        async def onboarding_state(self, **kwargs):
            assert kwargs["tenant_id"] == identity.device.tenant_id
            assert kwargs["class_id"] == identity.device.class_id
            if identity.after_probe:
                identity.after_probe()
            return status
    identity.app.state.program_client = Program("http://aiuditor.test", internal_token="test-program-token")


async def send_heartbeat(plane, identity, **changes):
    return await plane.post(HEARTBEAT, headers=headers(identity),
                            json={**identity.body, "uptime_s": 125, **changes})


@pytest.mark.parametrize("posture", ["selling", "n/a", "paused"])
async def test_heartbeat_commits_only_liveness_and_acknowledges_exact_probe(plane, identity, posture):
    identity.device.sell_state = posture
    ready_program(identity)
    before = vars(identity.device).copy()
    res = await send_heartbeat(plane, identity)
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["sell_state"] == posture
    assert identity.commits == 1 and identity.sessions == 2
    assert data["heartbeat_state"] == "recorded" and data["heartbeat_uptime_s"] == 125
    assert data["heartbeat_recorded_at"] == identity.device.last_heartbeat_at.isoformat()
    assert data["last_heartbeat_at"] == data["heartbeat_recorded_at"] == data["checked_at"]
    assert data["nonce"] == identity.body["nonce"]
    assert not data["selling_allowed"] and not data["activation_allowed"] and not data["tunnel_verified"]
    assert "onboarding_heartbeat_v1" in data["capabilities"]
    assert res.headers["cache-control"] == "no-store"
    after = vars(identity.device).copy()
    for field in ("last_heartbeat_at", "last_uptime_s"):
        after.pop(field)
        before.pop(field)
    assert before == after
    locks = [sql for sql in identity.sql if "FOR UPDATE" in sql or "FOR SHARE" in sql]
    assert len(locks) == 2
    assert "FOR UPDATE OF hypermesh_devices, hypermesh_host_registrations" in locks[0]
    assert "tenants" in locks[1] and "FOR SHARE" in locks[1]
    identity.body["nonce"] = secrets.token_hex(32)
    again = await send_heartbeat(plane, identity, uptime_s=126)
    assert again.status_code == 200 and identity.commits == 2
    assert again.json()["nonce"] == identity.body["nonce"]
    assert identity.device.last_uptime_s == 126


@pytest.mark.parametrize("status", ["unconfigured", "unavailable", "unauthorized",
                                   "writer_mismatch", "missing_suite", "invalid_response"])
async def test_blocked_program_never_writes_heartbeat(plane, identity, status):
    ready_program(identity, status)
    res = await send_heartbeat(plane, identity)
    assert res.status_code == 200 and res.json()["heartbeat_state"] == "blocked"
    assert res.json()["aiuditor_program_state"] == status
    assert identity.commits == 0 and identity.sessions == 1
    assert identity.device.last_heartbeat_at is None


@pytest.mark.parametrize("field,value", [
    ("sell_state", "draining"), ("sell_state", "off"), ("path_b_state", "green"),
    ("path_b_state", "suspended"), ("loaded_instance_state", "ready"),
    ("loaded_catalog_id", "a-model"), ("owner_close_requested_at", datetime.now(UTC)), ("lab", True),
    ("path_a", {"intake_result": "rejected"}),
])
async def test_operational_or_blocked_hosts_are_not_refreshed(plane, identity, field, value):
    ready_program(identity)
    setattr(identity.device, field, value)
    before = vars(identity.device).copy()
    res = await send_heartbeat(plane, identity)
    assert res.status_code == 409
    assert vars(identity.device) == before and identity.commits == 0


@pytest.mark.parametrize("kind,status", [
    ("archived", 410), ("inactive", 403), ("banned", 403),
    ("secret", 401), ("missing-class", 409), ("hold", 409),
])
async def test_authority_is_rechecked_after_network_probe(plane, identity, kind, status):
    def change():
        if kind == "archived":
            identity.device.archived_at = datetime.now(UTC)
        elif kind == "inactive":
            identity.active = False
        elif kind == "banned":
            identity.banned = uuid.uuid4()
        elif kind == "secret":
            identity.device.device_secret_hash = "f" * 64
        elif kind == "missing-class":
            identity.class_id = None
        elif kind == "hold":
            identity.device.owner_close_requested_at = datetime.now(UTC)
    identity.after_probe = change
    ready_program(identity)
    res = await send_heartbeat(plane, identity)
    assert res.status_code == status
    assert identity.device.last_heartbeat_at is None and identity.commits == 0


async def test_commit_failure_cannot_acknowledge_or_change_liveness(plane, identity):
    ready_program(identity)
    identity.fail_commit = True
    res = await send_heartbeat(plane, identity)
    assert res.status_code == 503
    assert "private commit failure" not in res.text and "recorded" not in res.text
    assert identity.device.last_heartbeat_at is None and identity.rollbacks == 1
    identity.fail_commit = False
    assert (await send_heartbeat(plane, identity)).status_code == 200


@pytest.mark.parametrize("uptime", [-1, 2**31, True, 1.5, "123", None])
async def test_invalid_uptime_never_reaches_database(plane, identity, uptime):
    res = await send_heartbeat(plane, identity, uptime_s=uptime)
    assert res.status_code == 422 and identity.sessions == 0


async def test_invalid_heartbeat_credential_never_calls_program_or_writes(plane, identity):
    ready_program(identity)
    bad_headers = {**headers(identity), "Authorization": "Bearer hm_dev_" + secrets.token_urlsafe(24)}
    res = await plane.post(HEARTBEAT, headers=bad_headers, json={**identity.body, "uptime_s": 0})
    assert res.status_code == 401 and identity.commits == 0 and identity.sessions == 1
