"""Real row locking, enrollment authority, token revocation and replay protection."""

import asyncio
import hashlib
import secrets
import time
import uuid
import httpx
import pytest
from fastapi import FastAPI, Request, HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from api.core.config import settings
from hypermesh_service import host_registration as reg, host_onboarding as ho
from hypermesh_service import machine_identity as mi, onboarding_certification as cert
from hypermesh_service.models import HypermeshDevice, HypermeshHostRegistration
from test_host_registration_postgres import account, payload, approved, headers
from test_machine_identity import proof

pytestmark = pytest.mark.integration


async def test_machine_binding_replay_and_retirement_across_transactions(
    async_engine, monkeypatch
):
    # Protocol double: issuer cryptography/SQL isolation is tested in AIuditor.
    bound = {}
    seen = set()
    tokens = set()

    async def authority(tid, operation, payload, **kwargs):
        from fastapi import HTTPException

        if operation == "introspect":
            return {"active": payload["digest"] in tokens, "bound": any(k[:2] == (str(tid), payload["device_id"]) for k in bound)}
        key = (str(tid), payload["device_id"], payload["request_id"])
        if key in bound and bound[key] != payload["public_key"]:
            raise HTTPException(409, "Already bound")
        if payload["nonce"] in seen:
            raise HTTPException(401, "Replay")
        seen.add(payload["nonce"])
        bound[key] = payload["public_key"]
        token = "hm_msi_" + payload["device_id"] + "." + secrets.token_urlsafe(32)
        tokens.add(hashlib.sha256(token.encode()).hexdigest())
        return {"access_token": token, "expires_in": 600, "token_type": "Bearer"}

    monkeypatch.setattr(mi, "authority", authority)
    maker = async_sessionmaker(async_engine, expire_on_commit=False)
    for module in (reg, ho, cert):
        monkeypatch.setattr(module, "get_session_maker", lambda: maker)
    monkeypatch.setattr(
        settings,
        "api_key_exchange_jwt_secret",
        "machine-tests-secret-with-at-least-32-chars",
    )
    app = FastAPI()
    for router in (reg.router, ho.router, mi.router):
        app.include_router(router, prefix="/api/v1")

    @app.get("/api/v1/hypermesh/agent/updates/test")
    @app.get("/api/v1/hypermesh/agent/jobs")
    async def guarded_jobs(request: Request):
        device = await mi.runtime_identity(
            request, request.headers["Authorization"][7:], None
        )
        return {"device_id": str(device)}

    person = await account(maker)
    body = payload()
    secret = "hm_dev_" + secrets.token_urlsafe(24)
    body.update(
        device_secret_hash=hashlib.sha256(secret.encode()).hexdigest(),
        credential_prefix=secret[7:15],
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://plane.test"
    ) as client:
        path = await approved(client, person, body)
        completed = await client.post(path + "/complete", headers=headers(person))
        assert completed.status_code == 200, completed.text
        device = uuid.UUID(completed.json()["device_id"])
        request = uuid.UUID(body["request_id"])
        tid = person["tenant_id"]
        key = Ed25519PrivateKey.generate()

        def signed(k=key):
            return proof(k, tid, now=int(time.time()), device=device, request=request)

        def auth(token):
            return {"X-Tenant-ID": str(tid), "Authorization": "Bearer " + token}

        def job_request(credential):
            return Request({"type": "http", "method": "GET", "scheme": "https",
                "server": ("plane.test", 443), "path": "/api/v1/hypermesh/agent/jobs",
                "query_string": b"", "state": {}, "headers": [
                    (k.lower().encode(), v.encode()) for k, v in auth(credential).items()]})

        # Existing installations may still use their unbound legacy credential.
        # Recovery preserves its real SQL/device binding and default job gate.
        async with maker() as session:
            row = await session.get(HypermeshDevice, device)
            original_path_a, original_path_b = dict(row.path_a), row.path_b_state
            row.path_a = {**row.path_a, "intake_result": "accepted"}
            row.path_b_state = "suspended"
            await session.commit()
        legacy_recovery = job_request(secret)
        assert await mi.runtime_identity(legacy_recovery, secret, device,
                                         allow_recertification=True) == device
        assert legacy_recovery.state.recertification_only is True
        with pytest.raises(HTTPException) as ordinary:
            await mi.runtime_identity(job_request(secret), secret, device)
        assert ordinary.value.status_code == 403
        async with maker() as session:
            row = await session.get(HypermeshDevice, device)
            row.path_a, row.path_b_state = original_path_a, original_path_b
            await session.commit()

        keys = [key, Ed25519PrivateKey.generate()]
        proofs = [signed(k) for k in keys]
        results = await asyncio.gather(
            *(
                client.post(
                    "/api/v1/hypermesh/agent/identity/bind",
                    headers=auth(secret),
                    json=p.model_dump(mode="json"),
                )
                for p in proofs
            )
        )
        assert sorted(r.status_code for r in results) == [200, 409], [
            r.text for r in results
        ]
        winner = next(i for i, r in enumerate(results) if r.status_code == 200)
        token = results[winner].json()["access_token"]
        check = {
            "protocol_version": 1,
            "device_id": str(device),
            "request_id": str(request),
            "nonce": secrets.token_hex(32),
        }
        r = await client.post(
            "/api/v1/hypermesh/agent/onboarding/check", headers=auth(token), json=check
        )
        assert r.status_code == 200, r.text
        r = await client.post(
            "/api/v1/hypermesh/agent/onboarding/check", headers=auth(secret), json=check
        )
        assert r.status_code == 401, r.text
        r = await client.post(
            "/api/v1/hypermesh/agent/identity/bind",
            headers=auth(secret),
            json=proofs[winner].model_dump(mode="json"),
        )
        assert r.status_code == 401, r.text
        r = await client.get("/api/v1/hypermesh/agent/jobs", headers=auth(token))
        assert r.status_code == 403, r.text  # Identity alone does not grant workloads.
        scope = {"type": "http", "method": "GET", "scheme": "https",
                 "server": ("plane.test", 443), "path": "/api/v1/hypermesh/agent/jobs",
                 "query_string": b"", "headers": [(k.lower().encode(), v.encode())
                     for k, v in auth(token).items()]}
        with pytest.raises(HTTPException) as denied:
            await mi.runtime_identity(Request(scope), token, None, allow_recertification=True)
        assert denied.value.status_code == 403  # Pending intake is not recertification.
        r = await client.get("/api/v1/hypermesh/agent/jobs", headers=auth(secret))
        assert r.status_code == 401, r.text  # Bootstrap cannot bypass runtime identity.
        r = await client.get(
            "/api/v1/hypermesh/agent/updates/test", headers=auth(secret)
        )
        assert r.status_code == 200, (
            r.text
        )  # Old binary can fetch its signed replacement.
        # Renewal authenticates only the proof: no browser or bootstrap bearer.
        fresh = signed(keys[winner])
        r = await client.post(
            "/api/v1/hypermesh/agent/identity/token",
            headers={"X-Tenant-ID": str(tid)},
            json=fresh.model_dump(mode="json"),
        )
        assert r.status_code == 200, r.text
        r = await client.post(
            "/api/v1/hypermesh/agent/identity/token",
            headers={"X-Tenant-ID": str(tid)},
            json=fresh.model_dump(mode="json"),
        )
        assert r.status_code == 401, r.text
        async with maker() as session:
            registration = await session.get(HypermeshHostRegistration, request)
            assert token not in repr(registration.machine_identity)
            row = await session.get(HypermeshDevice, device)
            row.path_a = {**row.path_a, "intake_result": "accepted"}
            row.path_b_state = "suspended"
            await session.commit()
        r = await client.get("/api/v1/hypermesh/agent/jobs", headers=auth(token))
        assert r.status_code == 403  # Default workload gate remains closed.
        recovering = Request({**scope, "state": {}})
        assert await mi.runtime_identity(recovering, token, None, allow_recertification=True) == device
        assert recovering.state.recertification_only is True
        async with maker() as session:
            row = await session.get(HypermeshDevice, device)
            row.path_b_state = "green"
            await session.commit()
        qualified = Request({**scope, "state": {"recertification_only": True}})
        assert await mi.runtime_identity(qualified, token, None, allow_recertification=True) == device
        assert qualified.state.recertification_only is False
        r = await client.get("/api/v1/hypermesh/agent/jobs", headers=auth(token))
        assert r.status_code == 200, (
            r.text
        )  # Server approval applies without another login.
        async with maker() as session:
            row = await session.get(HypermeshDevice, device)
            row.enrolled = False
            await session.commit()
        with pytest.raises(HTTPException) as retired:
            await mi.runtime_identity(Request({**scope, "state": {}}), token, None,
                                      allow_recertification=True)
        assert retired.value.status_code == 410
        r = await client.post(
            "/api/v1/hypermesh/agent/onboarding/check", headers=auth(token), json=check
        )
        assert r.status_code == 410, r.text
        r = await client.get(
            "/api/v1/hypermesh/agent/updates/test", headers=auth(secret)
        )
        assert r.status_code == 410, r.text

        # An enroll-token replacement has no browser-registration row. It must
        # bind a fresh signing key and stop accepting bootstrap for runtime use.
        replacement = uuid.uuid4()
        fresh_secret = "hm_dev_" + secrets.token_urlsafe(24)
        async with maker() as session:
            old = await session.get(HypermeshDevice, device)
            fields = {c.name: getattr(old, c.name) for c in HypermeshDevice.__table__.columns}
            fields.update(id=replacement, serial=str(replacement), host_name="replacement",
                          enrolled=True, wg_public_key=None,
                          device_secret_hash=hashlib.sha256(fresh_secret.encode()).hexdigest())
            session.add(HypermeshDevice(**fields))
            await session.commit()
        replacement_proof = proof(Ed25519PrivateKey.generate(), tid, now=int(time.time()),
                                  device=replacement, request=replacement)
        r = await client.post("/api/v1/hypermesh/agent/identity/bind", headers=auth(fresh_secret),
                              json=replacement_proof.model_dump(mode="json"))
        assert r.status_code == 200, r.text
        replacement_token = r.json()["access_token"]
        r = await client.get("/api/v1/hypermesh/agent/jobs", headers=auth(replacement_token))
        assert r.status_code == 200, r.text
        r = await client.get("/api/v1/hypermesh/agent/jobs", headers=auth(fresh_secret))
        assert r.status_code == 401, r.text
        bad = replacement_proof.model_copy(update={"request_id": uuid.uuid4(), "nonce": secrets.token_hex(32)})
        r = await client.post("/api/v1/hypermesh/agent/identity/bind", headers=auth(fresh_secret),
                              json=bad.model_dump(mode="json"))
        assert r.status_code == 401, r.text
