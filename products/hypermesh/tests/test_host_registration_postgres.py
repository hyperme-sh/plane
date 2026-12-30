"""Postgres-backed host registration through HTTP, across independent transactions."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib.util
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI, HTTPException
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.core.config import settings
from api.infrastructure.security.tenant_session_jwt import mint_host_setup_session, mint_tenant_session_jwt
from controlplane_db.models import (
    Group,
    Organization,
    Role,
    Tenant,
    User,
    UserGroupMembership,
)
from hypermesh_service.models import (
    HostOrganizationBinding,
    HypermeshDevice,
    HypermeshHardwareClass,
    HypermeshHostRegistration,
)
from hypermesh_service import host_registration as registration
from hypermesh_service import device_access

# The durable owner lookup, kept before the host_grants fixture replaces it.
durable_owner_lookup = device_access.session_host_org

pytestmark = pytest.mark.integration
BASE = "/api/v1/hypermesh/host-registrations"


@pytest.fixture
async def plane(async_engine, monkeypatch):
    maker = async_sessionmaker(async_engine, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(registration, "get_session_maker", lambda: maker)
    monkeypatch.setattr(settings, "api_key_exchange_jwt_secret", "registration-tests-secret-with-at-least-32-chars")
    app = FastAPI()
    app.include_router(registration.router, prefix="/api/v1")
    from hypermesh_service.host_management import router as host_management_router
    app.include_router(host_management_router, prefix="/api/v1")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://plane.test") as client:
        yield client, maker


async def account(maker, *, tenant_id=None, membership_subject=True):
    tenant_id = tenant_id or uuid.uuid4()
    subject = str(uuid.uuid4())
    org_id, member_id, role_id, group_id = (uuid.uuid4() for _ in range(4))
    email = f"{subject}@example.com"
    async with maker() as s:
        if await s.get(Tenant, tenant_id) is None:
            s.add(Tenant(id=tenant_id, name=f"registration-{tenant_id}", is_active=True))
            await s.flush()
            s.add(HypermeshHardwareClass(
                id=uuid.uuid4(), tenant_id=tenant_id, class_id="agx-large",
                vendor="NVIDIA", sku="AGX", module="Orin", memory_gb=64,
                public_sku=False, path_b_suite_id="core", hourly_rate_cents=0,
            ))
        s.add(Organization(id=org_id, tenant_id=tenant_id, legal_name=f"Host {org_id}"))
        s.add(Role(id=role_id, tenant_id=tenant_id, name=f"role-{role_id}", permissions=[]))
        await s.flush()
        s.add(User(id=member_id, tenant_id=tenant_id, keycloak_sub=subject if membership_subject else None,
                   email=email, first_name="Host", last_name="Owner", gender="unspecified", is_active=True))
        # Multiple accounts in one tenant share the existing host group.
        group = await s.scalar(select(Group).where(Group.tenant_id == tenant_id, Group.name == "host"))
        if group:
            group_id = group.id
        else:
            s.add(Group(id=group_id, tenant_id=tenant_id, name="host", role_id=role_id))
        s.add(HostOrganizationBinding(tenant_id=tenant_id, keycloak_sub=subject, organization_id=org_id))
        await s.flush()
        s.add(UserGroupMembership(id=uuid.uuid4(), tenant_id=tenant_id, user_id=member_id, group_id=group_id))
        await s.commit()
    return {"tenant_id": tenant_id, "subject": subject, "org_id": org_id,
            "member_id": member_id, "email": email}


def headers(person, client="hypermesh-native"):
    token = mint_tenant_session_jwt(
        claims={"sub": person["subject"], "email": person["email"], "azp": client},
        tenant_id=person["tenant_id"],
    )
    return {"Authorization": f"Bearer {token}", "X-Tenant-ID": str(person["tenant_id"])}


def payload():
    secret = "hm_dev_" + secrets.token_urlsafe(24)
    return {
        "request_id": str(uuid.uuid4()), "host_name": "host-" + secrets.token_hex(6),
        "class_id": "agx-large", "wg_public_key": base64.b64encode(secrets.token_bytes(32)).decode(),
        "device_secret_hash": hashlib.sha256(secret.encode()).hexdigest(),
        "credential_prefix": secret.removeprefix("hm_dev_")[:8],
        "hardware": {"profile": "jetson-agx", "architecture": "arm64", "cpu": "ARM",
                     "gpu": "NVIDIA", "system_memory_bytes": 64 * 2**30, "model_memory_bytes": 32 * 2**30},
    }


async def pending(client, person, body):
    res = await client.post(BASE, headers=headers(person), json=body)
    assert res.status_code == 200, res.text
    assert res.json()["state"] == "pending"
    return f'{BASE}/{body["request_id"]}'


async def approved(client, person, body):
    path = await pending(client, person, body)
    res = await client.post(path + "/decision", headers=headers(person, "controlplane-frontend"),
                            json={"decision": "approve"})
    assert res.status_code == 200, res.text
    return path


async def test_unknown_profile_enrolls_as_one_unadvertised_bronze_host(plane):
    client, maker = plane
    person = await account(maker)
    body = payload()
    body["class_id"] = "synthetic-single-host-profile"
    path = await approved(client, person, body)
    completed = await client.post(path + "/complete", headers=headers(person))
    assert completed.status_code == 200, completed.text
    retry = await client.post(path + "/complete", headers=headers(person))
    assert retry.json()["device_id"] == completed.json()["device_id"]
    async with maker() as session:
        device = await session.get(HypermeshDevice, uuid.UUID(completed.json()["device_id"]))
        assert device.enrolled and device.path_a["intake_result"] == "accepted"
        assert device.class_id == "bronze-generic"
        assert device.sell_state == "n/a" and device.path_b_state == "uncertified"


async def apple_class(maker, tenant_id):
    """Persist the actual test seed's class, not a Jetson stand-in."""
    from hypermesh_service.experimental_classes import DARWIN_LAB_CLASS_ID
    from hypermesh_service.store import new_seeded_store
    from hypermesh_service.seed import MARKETPLACE_TENANT_ID
    row = new_seeded_store().classes_for(MARKETPLACE_TENANT_ID)[DARWIN_LAB_CLASS_ID]
    async with maker() as s:
        s.add(HypermeshHardwareClass(id=uuid.uuid4(), tenant_id=tenant_id,
            class_id=row.id, **row.model_dump(exclude={"id", "tenant_id", "tokens_per_sec"})))
        await s.commit()


def apple_payload():
    body = payload()
    body.update(class_id="darwin-arm64-lab", host_name="macmini-" + secrets.token_hex(6),
        hardware={"profile": "apple-silicon", "architecture": "arm64", "cpu": "Apple M4",
                  "gpu": "metal accelerator", "system_memory_bytes": 16 * 2**30,
                  "model_memory_bytes": 12 * 2**30})
    return body


@pytest.mark.parametrize("runtime,tier", [("test", None), ("production", "test")])
async def test_apple_native_approval_creates_one_unadvertised_uncertified_device(plane, monkeypatch, runtime, tier):
    monkeypatch.setenv("FASTAPI_ENV", runtime)
    monkeypatch.delenv("HYPERMESH_DEPLOYMENT_TIER", raising=False)
    if tier is not None:
        monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", tier)
    client, maker = plane
    person = await account(maker)
    await apple_class(maker, person["tenant_id"])
    body = {**apple_payload(), "pause_selling": True}
    path = await pending(client, person, body)
    denied = await client.post(path + "/decision", headers=headers(person), json={"decision": "approve"})
    assert denied.status_code == 403  # native sessions cannot self-approve
    browser = headers(person, "controlplane-frontend")
    assert (await client.get(path, headers=browser)).json()["hardware"] == body["hardware"]
    assert (await client.post(path + "/decision", headers=browser, json={"decision": "approve"})).status_code == 200
    completed = await client.post(path + "/complete", headers=headers(person))
    assert completed.status_code == 200, completed.text
    retry = await client.post(path + "/complete", headers=headers(person))
    assert retry.json()["device_id"] == completed.json()["device_id"]
    async with maker() as s:
        device = await s.get(HypermeshDevice, uuid.UUID(completed.json()["device_id"]))
        assert device.class_id == "darwin-arm64-lab"
        assert device.host_org_id == person["org_id"]
        assert device.sell_state == "n/a" and device.path_b_state == "uncertified"
        assert device.path_a["intake_result"] == "pending"
        assert device.enrolled and not device.lab
        assert device.enroll_token_hash is None and device.enroll_token_prefix is None
        assert device.loaded_catalog_id is None
        assert device.device_secret_hash == body["device_secret_hash"]
        row = await s.get(HypermeshHostRegistration, uuid.UUID(body["request_id"]))
        assert row.request["hardware"] == body["hardware"]
        assert row.state == "completed"


async def test_apple_hardware_is_rechecked_before_device_creation(plane, monkeypatch):
    monkeypatch.setenv("FASTAPI_ENV", "test")
    client, maker = plane
    person = await account(maker)
    await apple_class(maker, person["tenant_id"])
    body = apple_payload()
    body["hardware"]["architecture"] = "amd64"
    failed = await client.post(BASE, headers=headers(person), json=body)
    assert failed.status_code == 409
    async with maker() as s:
        assert await s.get(HypermeshHostRegistration, uuid.UUID(body["request_id"])) is None
    body["hardware"]["architecture"] = "arm64"
    path = await approved(client, person, body)
    # Pre-upgrade pending records must satisfy today's checks on completion.
    async with maker() as s:
        row = await s.get(HypermeshHostRegistration, uuid.UUID(body["request_id"]))
        row.request = {**row.request, "hardware": {**row.request["hardware"], "gpu": "NVIDIA"}}
        await s.commit()
    failed = await client.post(path + "/complete", headers=headers(person))
    assert failed.status_code == 409
    async with maker() as s:
        row = await s.get(HypermeshHostRegistration, uuid.UUID(body["request_id"]))
        assert row.device_id is None and row.state == "approved"


async def test_apple_approval_cannot_complete_after_leaving_test_plane(plane, monkeypatch):
    monkeypatch.setenv("FASTAPI_ENV", "test")
    client, maker = plane
    person = await account(maker)
    await apple_class(maker, person["tenant_id"])
    body = apple_payload()
    path = await approved(client, person, body)
    monkeypatch.setenv("FASTAPI_ENV", "production")
    assert (await client.post(path + "/complete", headers=headers(person))).status_code == 409
    assert (await client.post(BASE, headers=headers(person), json=apple_payload())).status_code == 409


async def test_concurrent_complete_and_response_loss_create_one_device_and_event(plane):
    client, maker = plane
    person = await account(maker)
    body = payload()
    path = await approved(client, person, body)
    responses = await asyncio.gather(*[
        client.post(path + "/complete", headers=headers(person)) for _ in range(6)
    ])
    assert all(r.status_code == 200 for r in responses), [r.text for r in responses]
    device_ids = {r.json()["device_id"] for r in responses}
    assert len(device_ids) == 1
    async with maker() as s:
        device = await s.get(HypermeshDevice, uuid.UUID(next(iter(device_ids))))
        assert device.host_org_id == person["org_id"]
        assert device.device_secret_hash == body["device_secret_hash"]
        assert device.wg_public_key == body["wg_public_key"]
        assert device.enrolled and device.sell_state == "n/a"
        assert device.path_b_state == "uncertified" and device.path_a["intake_result"] == "pending"
        assert not device.lab and device.enroll_token_hash is None
        count = await s.scalar(text("SELECT count(*) FROM service_outbox WHERE envelope->>'correlation_id' = :id"),
                               {"id": body["request_id"]})
        assert count == 1
        # Registration bypasses the ordinary publisher, so qualify its actual
        # persisted producer against the same contract the HTTP receiver uses.
        from controlplane_events.envelope import ControlPlaneEventEnvelope
        from controlplane_events.http_consumer import producer_owns_event
        event_id, raw = (await s.execute(text(
            "SELECT id,envelope FROM service_outbox WHERE envelope->>'correlation_id' = :id"
        ), {"id": body["request_id"]})).one()
        envelope = ControlPlaneEventEnvelope.model_validate(raw)
        assert event_id == uuid.UUID(body["request_id"])
        assert envelope.service == "hypermesh"
        assert producer_owns_event(envelope.service, envelope.event_type)
    # A fresh HTTP client models process/response loss and reauthentication.
    async with httpx.AsyncClient(transport=client._transport, base_url="https://plane.test") as restarted:
        retried = await restarted.post(BASE, headers=headers(person), json=body)
        assert retried.status_code == 200
        assert retried.json()["device_id"] in device_ids
        assert retried.json()["state"] == "completed"
        assert body["device_secret_hash"] not in retried.text
        assert body["wg_public_key"] not in retried.text
        assert retried.headers["cache-control"] == "no-store"


async def test_identity_and_client_binding_cannot_be_overridden(plane):
    client, maker = plane
    person = await account(maker)
    other = await account(maker, tenant_id=person["tenant_id"])
    body = payload()
    path = await pending(client, person, body)
    for action in ("", "/complete", "/decision"):
        method = client.get if not action else client.post
        kwargs = {"json": {"decision": "approve"}} if action == "/decision" else {}
        client_id = "controlplane-frontend" if action == "/decision" else "hypermesh-native"
        res = await method(path + action, headers=headers(other, client_id), **kwargs)
        assert res.status_code == 404
    res = await client.post(path + "/decision", headers=headers(person), json={"decision": "approve"})
    assert res.status_code == 403
    res = await client.post(path + "/complete", headers=headers(person, "controlplane-frontend"))
    assert res.status_code == 403
    res = await client.post(BASE, headers=headers(person), json={**body, "host_org_id": str(other["org_id"])})
    assert res.status_code == 422
    res = await client.get(path, headers={"X-Tenant-ID": str(person["tenant_id"])})
    assert res.status_code == 401
    res = await client.get(path, headers={**headers(person), "X-Tenant-ID": str(uuid.uuid4())})
    assert res.status_code in (400, 403)


async def test_request_is_immutable_and_unapproved_completion_fails(plane):
    client, maker = plane
    person = await account(maker)
    body = payload()
    path = await pending(client, person, body)
    assert (await client.post(path + "/complete", headers=headers(person))).status_code == 409
    for change in ({"host_name": "changed"}, {"wg_public_key": payload()["wg_public_key"]},
                   {"device_secret_hash": "ab" * 32}):
        res = await client.post(BASE, headers=headers(person), json={**body, **change})
        assert res.status_code == 409
    async with maker() as s:
        assert await s.scalar(select(func.count()).select_from(HypermeshDevice).where(
            HypermeshDevice.tenant_id == person["tenant_id"])) == 0


async def test_device_code_setup_contract_reaches_first_onboarding_heartbeat(plane, monkeypatch):
    from hypermesh_service import host_onboarding
    from hypermesh_service.program_client import HttpProgramClient

    client, maker = plane
    person = await account(maker)
    tenant = person["tenant_id"]
    app = client._transport.app
    monkeypatch.setattr(host_onboarding, "get_session_maker", lambda: maker)
    app.include_router(host_onboarding.router, prefix="/api/v1")

    class ReadyProgram(HttpProgramClient):
        async def onboarding_state(self, *, tenant_id, class_id, nonce):
            assert tenant_id == tenant
            assert class_id == "agx-large"
            return "ready"

    app.state.program_client = ReadyProgram("https://program.example.invalid", internal_token="fixture-only")
    request = payload()
    device_secret = "hm_dev_" + secrets.token_urlsafe(24)
    request.update(
        device_secret_hash=hashlib.sha256(device_secret.encode()).hexdigest(),
        credential_prefix=device_secret[7:15],
    )
    # Fixture for the tenant-bound session Auth issues after device sign-in.
    # The installer does not need to paste a tenant ID or an enrollment token.
    setup_token = mint_host_setup_session(
        claims={"sub": person["subject"], "email": person["email"], "azp": "hypermesh-host-setup"},
        tenant_id=tenant,
    )
    setup = {"Authorization": f"Bearer {setup_token}"}
    created = await client.post(BASE, headers=setup, json=request)
    assert created.status_code == 200, created.text
    assert created.headers["cache-control"] == "no-store"
    pending_state = created.json()
    request_id = request["request_id"]
    path = f"{BASE}/{request_id}"
    # The Host combines this relative path with its trusted portal origin.
    assert pending_state["approval_path"] == f"/dashboard/hypermesh/host/approve/{request_id}"
    assert pending_state["state"] == "pending" and pending_state["device_id"] is None
    assert {"user_code", "device_code", "issued_enroll_token"}.isdisjoint(pending_state)

    decision = {"decision": "approve"}
    assert (await client.post(path + "/decision", headers=setup, json=decision)).status_code == 403
    assert (await client.post(path + "/complete", headers=setup)).status_code == 409

    browser = headers(person, "controlplane-frontend")
    visible = await client.get(path, headers=browser)
    assert visible.status_code == 200 and visible.json() == pending_state
    accepted = await client.post(path + "/decision", headers=browser, json=decision)
    assert accepted.status_code == 200 and accepted.json()["state"] == "approved"
    assert (await client.get(path, headers=setup)).json()["state"] == "approved"

    completed = await client.post(path + "/complete", headers=setup)
    assert completed.status_code == 200, completed.text
    assert completed.json()["state"] == "completed"
    device_id = uuid.UUID(completed.json()["device_id"])
    assert device_secret not in completed.text

    heartbeat = await client.post(
        "/api/v1/hypermesh/agent/onboarding/heartbeat",
        headers={"Authorization": f"Bearer {device_secret}", "X-Tenant-ID": str(tenant)},
        json={
            "protocol_version": 1, "request_id": request_id, "device_id": str(device_id),
            "nonce": secrets.token_hex(32), "uptime_s": 120,
        },
    )
    assert heartbeat.status_code == 200, heartbeat.text
    assert heartbeat.json()["heartbeat_state"] == "recorded"
    async with maker() as session:
        device = await session.get(HypermeshDevice, device_id)
        assert device.enrolled and device.last_heartbeat_at is not None
        assert device.last_uptime_s == 120
        assert device.sell_state == "n/a"
        assert device.enroll_token_hash is None


@pytest.mark.parametrize("terminal", ["denied", "expired"])
async def test_terminal_request_cannot_complete_or_be_reapproved(plane, terminal):
    client, maker = plane
    person = await account(maker)
    body = payload()
    path = await pending(client, person, body)
    if terminal == "denied":
        res = await client.post(path + "/decision", headers=headers(person, "controlplane-frontend"),
                                json={"decision": "deny"})
        assert res.status_code == 200
    else:
        async with maker() as s:
            row = await s.get(HypermeshHostRegistration, uuid.UUID(body["request_id"]))
            row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await s.commit()
    assert (await client.get(path, headers=headers(person))).json()["state"] == terminal
    assert (await client.post(path + "/complete", headers=headers(person))).status_code == 409
    res = await client.post(path + "/decision", headers=headers(person, "controlplane-frontend"),
                            json={"decision": "approve"})
    assert res.status_code == 409


async def test_archived_device_cannot_be_revived_or_reuse_key(plane):
    client, maker = plane
    person = await account(maker)
    body = payload()
    path = await approved(client, person, body)
    first = await client.post(path + "/complete", headers=headers(person))
    assert first.status_code == 200
    async with maker() as s:
        device = await s.get(HypermeshDevice, uuid.UUID(first.json()["device_id"]))
        device.archived_at = datetime.now(UTC)
        device.enrolled = False
        device.device_secret_hash = None
        await s.commit()
    assert (await client.post(path + "/complete", headers=headers(person))).status_code == 410
    new = {**payload(), "host_name": body["host_name"], "wg_public_key": body["wg_public_key"]}
    new_path = await approved(client, person, new)
    assert (await client.post(new_path + "/complete", headers=headers(person))).status_code == 409
    fresh = {**payload(), "host_name": body["host_name"]}
    fresh_path = await approved(client, person, fresh)
    result = await client.post(fresh_path + "/complete", headers=headers(person))
    assert result.status_code == 200
    assert result.json()["device_id"] != first.json()["device_id"]


async def test_same_owner_registration_replaces_the_enrolled_install(plane, monkeypatch):
    client, maker = plane
    retired = []

    async def retire(request, tid, device_id, actor):
        # Stands in for the store-backed host retirement covered by deenroll tests.
        retired.append((device_id, actor))
        async with maker() as s:
            device = await s.get(HypermeshDevice, device_id)
            device.archived_at = datetime.now(UTC)
            device.enrolled = False
            device.device_secret_hash = None
            await s.commit()

    monkeypatch.setattr(registration, "retire_replaced_install", retire)
    person = await account(maker)
    other = await account(maker, tenant_id=person["tenant_id"])
    body = payload()
    first = await client.post(await approved(client, person, body) + "/complete", headers=headers(person))
    assert first.status_code == 200, first.text
    taken = {**payload(), "host_name": body["host_name"]}
    res = await client.post(await approved(client, other, taken) + "/complete", headers=headers(other))
    assert res.status_code == 409
    assert retired == []
    # A replacement that cannot complete never retires the live install.
    reused = {**payload(), "host_name": body["host_name"], "wg_public_key": body["wg_public_key"]}
    res = await client.post(await approved(client, person, reused) + "/complete", headers=headers(person))
    assert res.status_code == 409
    assert retired == []
    again = {**payload(), "host_name": body["host_name"]}
    second = await client.post(await approved(client, person, again) + "/complete", headers=headers(person))
    assert second.status_code == 200, second.text
    assert retired == [(uuid.UUID(first.json()["device_id"]), f"session:{person['subject']}")]
    assert second.json()["device_id"] != first.json()["device_id"]
    async with maker() as s:
        device = await s.get(HypermeshDevice, uuid.UUID(second.json()["device_id"]))
        assert device.enrolled and device.host_name == body["host_name"]


async def test_global_key_conflict_rolls_back_even_across_tenants(plane):
    client, maker = plane
    first, second = await account(maker), await account(maker)
    a = payload()
    b = {**payload(), "wg_public_key": a["wg_public_key"]}
    paths = [await approved(client, first, a), await approved(client, second, b)]
    replies = await asyncio.gather(*[
        client.post(path + "/complete", headers=headers(person))
        for path, person in zip(paths, (first, second))
    ])
    assert sorted(r.status_code for r in replies) == [200, 409]
    async with maker() as s:
        assert await s.scalar(select(func.count()).select_from(HypermeshDevice).where(
            HypermeshDevice.wg_public_key == a["wg_public_key"])) == 1
        rows = (await s.scalars(select(HypermeshHostRegistration).where(
            HypermeshHostRegistration.id.in_([uuid.UUID(a["request_id"]), uuid.UUID(b["request_id"])])))).all()
        assert sorted(row.state for row in rows) == ["approved", "completed"]


async def test_commit_failure_returns_retryable_error_without_partial_device(plane, monkeypatch):
    client, maker = plane
    person = await account(maker)
    body = payload()
    path = await approved(client, person, body)
    async def fail_commit(self):
        raise SQLAlchemyError("simulated commit failure")
    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", fail_commit)
        result = await client.post(path + "/complete", headers=headers(person))
        assert result.status_code == 503
    async with maker() as s:
        row = await s.get(HypermeshHostRegistration, uuid.UUID(body["request_id"]))
        assert row.state == "approved" and row.device_id is None
        assert await s.scalar(select(func.count()).select_from(HypermeshDevice).where(
            HypermeshDevice.tenant_id == person["tenant_id"])) == 0
    assert (await client.post(path + "/complete", headers=headers(person))).status_code == 200


async def test_membership_and_bans_are_rechecked_after_approval(plane, owner_bans):
    client, maker = plane
    person = await account(maker, membership_subject=False)
    body = payload()
    path = await approved(client, person, body)
    async with maker() as s:
        member = await s.get(User, person["member_id"])
        member.is_active = False
        await s.commit()
    assert (await client.post(path + "/complete", headers=headers(person))).status_code == 403
    async with maker() as s:
        member = await s.get(User, person["member_id"])
        member.is_active = True
        await s.commit()
    owner_bans.add((person["tenant_id"], "user", person["member_id"]))
    assert (await client.post(path + "/complete", headers=headers(person))).status_code == 403


def test_current_registration_schema_forces_tenant_isolation(migrated_postgres):
    engine = create_engine(migrated_postgres)
    with engine.connect() as cx:
        transaction = cx.begin()
        try:
            row = cx.execute(text("SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                                  "WHERE oid = 'hypermesh_host_registrations'::regclass")).one()
            assert row == (True, True)
            assert cx.scalar(text("SELECT count(*) FROM pg_policy "
                                  "WHERE polrelid = 'hypermesh_host_registrations'::regclass")) == 1
            tid, org, rid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            cx.execute(text("INSERT INTO tenants (id, name, is_active) VALUES (:id, :name, true)"),
                       {"id": tid, "name": f"rls-{tid}"})
            cx.execute(text("INSERT INTO organizations (id, tenant_id, legal_name) VALUES (:id, :tid, :name)"),
                       {"id": org, "tid": tid, "name": f"org-{org}"})
            cx.execute(text("INSERT INTO hypermesh_host_registrations "
                            "(id, tenant_id, owner_sub, host_org_id, request, state, created_at, expires_at) "
                            "VALUES (:id, :tid, 'owner', :org, '{}'::jsonb, 'pending', now(), now())"),
                       {"id": rid, "tid": tid, "org": org})
            role = "registration_rls_" + uuid.uuid4().hex
            cx.execute(text(f'CREATE ROLE "{role}" NOLOGIN'))
            cx.execute(text(f'GRANT SELECT ON hypermesh_host_registrations TO "{role}"'))
            cx.execute(text(f'SET LOCAL ROLE "{role}"'))
            cx.execute(text("SELECT set_config('app.current_tenant_id', '', true)"))
            assert cx.scalar(text("SELECT count(*) FROM hypermesh_host_registrations")) == 0
            cx.execute(text("SELECT set_config('app.current_tenant_id', :tid, true)"), {"tid": str(tid)})
            assert cx.scalar(text("SELECT count(*) FROM hypermesh_host_registrations")) == 1
            cx.execute(text("SELECT set_config('app.current_tenant_id', :tid, true)"), {"tid": str(uuid.uuid4())})
            assert cx.scalar(text("SELECT count(*) FROM hypermesh_host_registrations")) == 0
        finally:
            transaction.rollback()
    engine.dispose()


async def test_registration_uses_only_owned_outbox(plane):
    client, maker = plane
    person = await account(maker)
    body = payload()
    path = await approved(client, person, body)
    result = await client.post(path + "/complete", headers=headers(person))
    assert result.status_code == 200
    assert (await client.post(path + "/complete", headers=headers(person))).status_code == 200
    async with maker() as session:
        from sqlalchemy import text
        row = await session.get(HypermeshHostRegistration, uuid.UUID(body["request_id"]))
        assert row.enrollment_event is None
        event = (await session.execute(text("SELECT envelope FROM service_outbox WHERE id=:id"),
                    {"id": row.id})).scalar_one()
        assert event["payload"]["device_id"] == result.json()["device_id"]
        assert event["tenant_id"] == str(person["tenant_id"])


async def test_onboarding_certificate_is_atomic_immutable_and_owner_bound(plane, monkeypatch):
    from hypermesh_service.models import HypermeshCatalogEntry, HypermeshOnboardingRun
    from hypermesh_service import onboarding_certification as cert

    reg_client, maker = plane
    monkeypatch.setattr(cert, "get_session_maker", lambda: maker)
    monkeypatch.setenv("HYPERMESH_RUNTIME_IMAGE_REPOSITORIES", '["registry.test/runtime"]')
    runtime_image = "registry.test/runtime:test"
    person = await account(maker)
    body = payload()
    secret = "hm_dev_" + secrets.token_urlsafe(24)
    body["device_secret_hash"] = hashlib.sha256(secret.encode()).hexdigest()
    body["credential_prefix"] = secret[7:15]
    path = await approved(reg_client, person, body)
    completed = await reg_client.post(path + "/complete", headers=headers(person))
    assert completed.status_code == 200
    device_id = uuid.UUID(completed.json()["device_id"])
    program = {"suite_id":"pack-v1", "catalog_id":"model", "file_hash":"sha256:"+"a"*64,
               "context_tokens":4096, "decode_tok_s":10.0, "thermal_c":None}
    async def program_contract(*args, **kwargs):
        assert kwargs["tenant_id"] == person["tenant_id"]
        return program
    monkeypatch.setattr(cert, "certification_program", program_contract)
    async with maker() as session:
        device = await session.get(HypermeshDevice, device_id)
        device.path_a = {**device.path_a, "intake_result":"accepted"}
        session.add(HypermeshCatalogEntry(
            id=uuid.uuid4(), tenant_id=person["tenant_id"], catalog_id="model",
            artifact_name="reviewed", class_id="agx-large", file_hash=program["file_hash"],
            image_ref=runtime_image,
            runtime="nvidia", format="gguf", advertised_context=4096, size_bytes=1234,
            onboarding_source_ref="bartowski/model@"+"a"*40+"/model.gguf",
            certified=True, per_1k_token_cents=0, loaded_hour_min_cents=0,
        ))
        await session.commit()
    app = FastAPI()
    app.include_router(cert.router, prefix="/api/v1")
    hdr = {"Authorization":"Bearer "+secret,"X-Tenant-ID":str(person["tenant_id"])}
    query = {"protocol_version":1, "request_id":body["request_id"],
             "device_id":str(device_id),"run_id":str(uuid.uuid4()),"nonce":secrets.token_hex(32)}
    prefix = "/api/v1/hypermesh/agent/onboarding/certification"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="https://plane.test") as client:
        plans = await asyncio.gather(*[client.post(prefix+"/plan",headers=hdr,json=query) for _ in range(3)])
        assert all(r.status_code==200 for r in plans), [r.text for r in plans]
        from hypermesh_service.persist import SqlPersistSession

        reserved = SqlPersistSession._claimed_benchmarks(person["tenant_id"], device_id)
        async with maker() as session:
            assert await session.scalar(reserved) == device_id
        digest = plans[0].json()["manifest_sha256"]
        assert {r.json()["manifest_sha256"] for r in plans} == {digest}
        query["manifest_sha256"] = digest
        evidence = {"host_image_hash":"sha256:"+"c"*64, "file_hash":program["file_hash"],
            "image_ref":runtime_image,
            "sample_ms":100,"tokens_per_second":10.0,"thermal_c":None,
            "context_tokens":4096,"prompt_tokens":4080,"generated_tokens":16,
            "context_elapsed_ms":100,"cleanup_complete":True,"tunnel_verified":True}
        results = await asyncio.gather(*[client.post(prefix+"/result",headers=hdr,
            json={**query,"evidence":evidence}) for _ in range(3)])
        assert all(r.status_code==200 and r.json()["state"]=="passed" for r in results), [r.text for r in results]
        changed = await client.post(prefix+"/result",headers=hdr,json={**query,"evidence":{**evidence,"sample_ms":101}})
        assert changed.status_code==409
        approval={"run_id":query["run_id"],"manifest_sha256":digest}
        other = await account(maker, tenant_id=person["tenant_id"])
        denied = await client.post("/api/v1/hypermesh/host-onboarding/approve-activation",
                                   headers=headers(other),json=approval)
        assert denied.status_code==403
        assert (await client.post("/api/v1/hypermesh/host-onboarding/approve-activation",
                                  headers=headers(person),json=approval)).status_code==200
        permitted = await client.post(prefix+"/activation",headers=hdr,json=query)
        assert permitted.status_code==200, permitted.text
        assert permitted.json()["activation_allowed"] and not permitted.json()["selling_allowed"]
        async with maker() as session:
            device = await session.get(HypermeshDevice,device_id)
            assert device.path_b_state=="green" and device.sell_state=="n/a"
            assert await session.scalar(reserved) is None
            # Carry the enrolled, certified row into marketplace placement without a resume.
            from hypermesh_service.domain.models import Device, LeaseCreate
            from hypermesh_service.leases import pick_device_with_grace
            from hypermesh_service.store import new_seeded_store

            store = new_seeded_store()
            enrolled = Device.model_validate(device, from_attributes=True)
            tenant = enrolled.tenant_id
            slots = store.devices_for(tenant)
            slots[device_id] = enrolled.model_copy(update={"last_heartbeat_at": datetime.now(UTC)})
            request = LeaseCreate(request_id=uuid.uuid4(), kind="p1_hardware", class_id=enrolled.class_id)
            selected = await pick_device_with_grace(store, tenant, request)
            assert selected.id == device_id and selected.sell_state == "n/a"
            run = await session.get(HypermeshOnboardingRun,uuid.UUID(query["run_id"]))
            stored = evidence.copy()
            stored["image_digest"] = stored.pop("image_ref")
            assert run.evidence == stored and run.approved_by == person["subject"]
            device.owner_close_requested_at = datetime.now(UTC)
            await session.commit()
        assert (await client.post(prefix+"/activation",headers=hdr,json=query)).status_code==409

        # Exercise FORCE RLS using a non-owner role, not the superuser fixture.
        async with maker() as session:
            role = "onboarding_rls_" + uuid.uuid4().hex
            await session.execute(text(f'CREATE ROLE "{role}" NOLOGIN'))
            await session.execute(text(f'GRANT SELECT ON hypermesh_onboarding_runs TO "{role}"'))
            await session.execute(text(f'SET LOCAL ROLE "{role}"'))
            await session.execute(text("SELECT set_config('app.current_tenant_id', '', true)"))
            assert await session.scalar(select(func.count()).select_from(HypermeshOnboardingRun)) == 0
            await session.execute(text("SELECT set_config('app.current_tenant_id', :tid, true)"),
                                  {"tid": str(person["tenant_id"])})
            assert await session.scalar(select(func.count()).select_from(HypermeshOnboardingRun)) == 1
            await session.execute(text("SELECT set_config('app.current_tenant_id', :tid, true)"),
                                  {"tid": str(uuid.uuid4())})
            assert await session.scalar(select(func.count()).select_from(HypermeshOnboardingRun)) == 0
            await session.rollback()


@pytest.mark.asyncio
async def test_host_management_context_rechecks_durable_browser_authority(plane):
    client, maker = plane
    person = await account(maker)
    url = "/api/v1/hypermesh/host-management/context"
    native = await client.get(url, headers=headers(person))
    assert native.status_code == 403
    browser = headers(person, client="controlplane-frontend")
    response = await client.get(url, headers=browser)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"tenant_id": str(person["tenant_id"]),
                               "host_org_id": str(person["org_id"]),
                               "subject": person["subject"]}
    cross_tenant = await client.get(url, headers=browser | {"X-Tenant-ID": str(uuid.uuid4())})
    assert cross_tenant.status_code == 403
    async with maker() as session:
        member = await session.get(User, person["member_id"])
        member.is_active = False
        await session.commit()
    revoked = await client.get(url, headers=browser)
    assert revoked.status_code == 403


async def test_email_only_owner_binding_survives_browser_session_and_rechecks_membership(plane):
    from fastapi import HTTPException
    client, maker = plane
    person = await account(maker, membership_subject=False)
    body = payload()
    path = await approved(client, person, body)
    assert (await client.post(path + "/complete", headers=headers(person))).status_code == 200
    # Repeated creation with the original client payload remains idempotent;
    # server-owned membership metadata is not part of that payload.
    assert (await client.post(BASE, headers=headers(person), json=body)).status_code == 200
    async with maker() as s:
        row = await s.get(HypermeshHostRegistration, uuid.UUID(body["request_id"]))
        saved = row.request["_owner_membership"]
        assert saved == {"id": str(person["member_id"]), "email": person["email"]}
        claims = {"sub": row.owner_sub, "email": saved["email"]}
        assert await registration.owner(s, person["tenant_id"], claims,
            expected_member_id=saved["id"]) == person["org_id"]
        with pytest.raises(HTTPException) as mismatch:
            await registration.owner(s, person["tenant_id"], claims,
                expected_member_id=str(uuid.uuid4()))
        assert mismatch.value.status_code == 403
        member = await s.get(User, person["member_id"])
        member.is_active = False
        await s.flush()
        with pytest.raises(HTTPException) as inactive:
            await registration.owner(s, person["tenant_id"], claims,
                expected_member_id=saved["id"])
        assert inactive.value.status_code == 403


async def test_device_writes_resolve_the_durable_host_grant(plane, monkeypatch):
    _, maker = plane
    import controlplane_tenancy.db_session as db_session

    monkeypatch.setattr(db_session, "get_session_maker", lambda: maker)
    person = await account(maker)
    other = await account(maker, tenant_id=person["tenant_id"])
    claims = {"sub": person["subject"], "email": person["email"]}
    assert await durable_owner_lookup(person["tenant_id"], claims) == person["org_id"]
    assert await durable_owner_lookup(other["tenant_id"], {
        "sub": other["subject"], "email": other["email"],
    }) == other["org_id"]
    # A grant in another tenant does not carry over.
    with pytest.raises(HTTPException) as foreign:
        await durable_owner_lookup(uuid.uuid4(), claims)
    assert foreign.value.status_code == 403
    async with maker() as session:
        member = await session.get(User, person["member_id"])
        member.is_active = False
        await session.commit()
    with pytest.raises(HTTPException) as revoked:
        await durable_owner_lookup(person["tenant_id"], claims)
    assert revoked.value.status_code == 403


async def test_native_mac_certificate_commit_is_durable_and_replay_safe(plane, monkeypatch):
    """Exercise native SQL writes through a genuinely enrolled Apple fixture."""
    from datetime import timedelta
    import json
    from hypermesh_service import native_certification as native
    from hypermesh_service import onboarding_certification as cert
    from hypermesh_service.models import HypermeshCatalogEntry, HypermeshJob, HypermeshOnboardingRun, HypermeshScorecard
    from sqlalchemy import func

    monkeypatch.setenv('HYPERMESH_DEPLOYMENT_TIER','test')
    monkeypatch.setenv('HYPERMESH_NATIVE_METAL_POLICY',json.dumps({'runtime_sha256':'b'*64,'collector_commit':'d'*40}))
    reg_client,maker=plane
    monkeypatch.setattr(cert,'get_session_maker',lambda:maker)
    person=await account(maker)
    await apple_class(maker,person['tenant_id'])
    registration_body=apple_payload()
    secret='hm_dev_'+secrets.token_urlsafe(24)
    registration_body['device_secret_hash']=hashlib.sha256(secret.encode()).hexdigest()
    registration_body['credential_prefix']=secret[7:15]
    path=await approved(reg_client,person,registration_body)
    enrolled=await reg_client.post(path+'/complete',headers=headers(person))
    assert enrolled.status_code==200,enrolled.text
    did=uuid.UUID(enrolled.json()['device_id'])
    reference=dict(suite_id='pack-v1',catalog_id='native-model',file_hash='sha256:'+'a'*64,
                   context_tokens=4096,decode_tok_s=40.0,thermal_c=None)
    async def program(*args,**kwargs):
        assert kwargs['expected_runtime']==native.PROTOCOL
        return reference
    monkeypatch.setattr(cert,'certification_program',program)
    async with maker() as session:
        session.add(HypermeshCatalogEntry(id=uuid.uuid4(),tenant_id=person['tenant_id'],
            catalog_id='native-model',artifact_name='native-model.gguf',class_id=native.CLASS,
            file_hash=reference['file_hash'],runtime=native.PROTOCOL,format='gguf',advertised_context=4096,
            size_bytes=1234,onboarding_source_ref='bartowski/model@'+'a'*40+'/model.gguf',
            per_1k_token_cents=0,loaded_hour_min_cents=0))
        await session.commit()
    app=FastAPI();app.state.program_client=object();app.include_router(native.router,prefix='/api/v1')
    hdr={'Authorization':'Bearer '+secret,'X-Tenant-ID':str(person['tenant_id'])}
    query=dict(protocol_version=1,request_id=registration_body['request_id'],device_id=str(did),
               run_id=str(uuid.uuid4()),nonce=secrets.token_hex(32),environment_hash='sha256:'+'e'*64,hardware_fingerprint='f'*64)
    base='/api/v1/hypermesh/agent/onboarding/native-certification'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://plane.test',headers=hdr) as client:
        plans=await asyncio.gather(*[client.post(base+'/plan',json=query) for _ in range(3)])
        assert all(r.status_code==200 for r in plans),[r.text for r in plans]
        start=datetime.now(UTC)
        evidence=dict(environment_hash=query['environment_hash'],hardware_fingerprint=query['hardware_fingerprint'],
            file_hash=reference['file_hash'],runtime_sha256='b'*64,collector_commit='d'*40,os='darwin',arch='arm64',
            started_at=start.isoformat(),completed_at=(start+timedelta(seconds=3)).isoformat(),
            samples=[dict(captured_at=(start+timedelta(seconds=i)).isoformat(),elapsed_ms=900,
                average_ns=800000000.0,prompt_tokens=0,depth_tokens=4064,generated_tokens=32,gpu_layers=99,
                device='MTL0',backend='metal') for i in range(3)],cleanup_complete=True,physical_acceptance=False)
        body={k:v for k,v in query.items() if k not in ('environment_hash','hardware_fingerprint')}
        body.update(manifest_sha256=plans[0].json()['manifest_sha256'],evidence=evidence)
        # A scorecard write failure must roll back the certificate and job too.
        from sqlalchemy import event
        from sqlalchemy.exc import SQLAlchemyError
        def fail_scorecard(session, flush_context, instances):
            if any(isinstance(row,HypermeshScorecard) for row in session.new):
                raise SQLAlchemyError('injected native scorecard failure')
        event.listen(maker.class_.sync_session_class,'before_flush',fail_scorecard)
        try:
            failed=await client.post(base+'/result',json=body)
            assert failed.status_code==503,failed.text
        finally:
            event.remove(maker.class_.sync_session_class,'before_flush',fail_scorecard)
        async with maker() as session:
            device=await session.get(HypermeshDevice,did)
            saved=await session.get(HypermeshOnboardingRun,uuid.UUID(query['run_id']))
            assert device.path_b_state=='uncertified' and device.certified_environment_hash is None
            assert saved.state=='planned' and saved.evidence is None
            assert await session.get(HypermeshJob,saved.id) is None
        results=await asyncio.gather(*[client.post(base+'/result',json=body) for _ in range(3)])
        assert all(r.status_code==200 and r.json()['state']=='passed' for r in results),[r.text for r in results]
        async with maker() as session:
            device=await session.get(HypermeshDevice,did)
            run=await session.get(HypermeshOnboardingRun,uuid.UUID(query['run_id']))
            job=await session.get(HypermeshJob,run.id)
            scores=(await session.scalars(select(HypermeshScorecard).where(HypermeshScorecard.device_id==did))).all()
            assert device.sell_state=='n/a' and device.path_a['intake_result']=='pending'
            assert device.certified_environment_hash==device.observed_environment_hash==query['environment_hash']
            assert device.last_path_b_at==run.completed_at==job.result_effects_completed_at
            assert job.status=='passed' and len(scores)==1 and scores[0].certification_job_id==job.id
            assert scores[0].recorded_at==run.completed_at and not scores[0].sustained
            assert await session.scalar(select(func.count()).select_from(HypermeshJob).where(HypermeshJob.device_id==did))==1
        # Restart the HTTP app/store without carrying over a process-local cache.
        restarted=FastAPI();restarted.state.program_client=object();restarted.include_router(native.router,prefix='/api/v1')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=restarted),base_url='https://plane.test',headers=hdr) as after_restart:
            response=await after_restart.post(base+'/result',json=body)
            assert response.status_code==200 and response.json()['state']=='passed'
            wrong={**body,'device_id':str(uuid.uuid4())}
            assert (await after_restart.post(base+'/result',json=wrong)).status_code in (401,404)
