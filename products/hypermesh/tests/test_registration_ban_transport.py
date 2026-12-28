"""Only the declared TEST registration and synthetic renter can consult staged User."""
import secrets
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import HTTPException

from hypermesh_service import host_registration, identity_authority
from hypermesh_service.marketplace_fixture import PRIMARY, TENANT
from hypermesh_service.startup_lease import ISSUER

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("real_host_authority")]
SUBJECT = "b5c6ec59-ffbd-5516-b65d-90fa3c14a7e1"


@pytest.fixture
def staged(monkeypatch):
    token = secrets.token_hex(32)
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    monkeypatch.setenv("KEYCLOAK_ISSUER", ISSUER)
    monkeypatch.setenv("HOST_IDENTITY_OWNER_TOKEN", token)
    monkeypatch.delenv("HOST_IDENTITY_OWNER_URL", raising=False)
    monkeypatch.delenv("HOST_IDENTITY_OWNER_TOKEN_FILE", raising=False)
    state = SimpleNamespace(token=token, seen=[], status=200, override={}, path="bans", tenant=TENANT)

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, *, headers, json):
            assert url == "http://user:8000/api/v1/internal/host-authority/" + state.path
            assert headers == {"Authorization": "Bearer " + token, "X-Tenant-ID": state.tenant}
            state.seen.append(json)
            result = dict(version=1, request_id=json["request_id"], tenant_id=state.tenant,
                          operation="bans", observed_at=datetime.now(UTC).isoformat(), banned=False)
            result.update(state.override)
            return httpx.Response(state.status, json=result, request=httpx.Request("POST", url))

    monkeypatch.setattr(identity_authority.httpx, "AsyncClient", Client)
    return state


async def test_registration_preserves_local_checks_and_obeys_current_bans(staged, monkeypatch):
    assert not identity_authority._host_selected()
    member = identity_authority.HostMember(uuid4(), "host@example.invalid", True, SUBJECT,
                                           (uuid4(), uuid4()), True)
    active = AsyncMock(return_value=True)
    lookup = AsyncMock(return_value=member)
    monkeypatch.setattr(host_registration, "tenant_is_active", active)
    monkeypatch.setattr(host_registration, "load_host_member", lookup)
    session = SimpleNamespace(scalar=AsyncMock(return_value=SimpleNamespace(organization_id=UUID(PRIMARY))))
    args = session, UUID(TENANT), {"sub": SUBJECT}
    assert await host_registration.owner(*args) == UUID(PRIMARY)
    active.assert_awaited_once()
    lookup.assert_awaited_once()
    body, = staged.seen
    assert UUID(body["request_id"]).version == 4
    assert body == dict(version=1, operation="bans", tenant_id=TENANT, request_id=body["request_id"],
                        users=[str(member.id), SUBJECT], groups=list(map(str, member.group_ids)), devices=[])
    staged.override["banned"] = True
    with pytest.raises(HTTPException) as exc:
        await host_registration.owner(*args)
    assert exc.value.status_code == 403 and len(staged.seen) == 2
    active.return_value = False
    with pytest.raises(HTTPException) as exc:
        await host_registration.owner(*args)
    assert exc.value.status_code == 403 and len(staged.seen) == 2


@pytest.mark.parametrize("case", ["tier", "issuer", "reuse", "subject", "org", "tenant", "groups",
                                  "device", "unrelated", "wrong_binding", "invalid_bool", "redirect"])
async def test_fail_closed(staged, monkeypatch, case):
    if case == "tier":
        monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "production")
    if case == "issuer":
        monkeypatch.setenv("KEYCLOAK_ISSUER", "https://other.invalid")
    if case == "reuse":
        monkeypatch.setenv("PLANE_USER_BANS_TOKEN", staged.token)
    if case == "wrong_binding":
        staged.override["request_id"] = str(uuid4())
    if case == "invalid_bool":
        staged.override["banned"] = "false"
    if case == "redirect":
        staged.status = 307
    with pytest.raises(HTTPException) as exc:
        await identity_authority.subject_banned(
            None, uuid4() if case == "tenant" else UUID(TENANT),
            registration_org=None if case == "unrelated" else uuid4() if case == "org" else UUID(PRIMARY),
            users=[uuid4(), uuid4() if case == "subject" else UUID(SUBJECT)],
            groups=[] if case == "groups" else [uuid4()],
            devices=[uuid4()] if case == "device" else [],
        )
    assert exc.value.status_code == 503
    assert len(staged.seen) == int(case in {"wrong_binding", "invalid_bool", "redirect"})


@pytest.mark.parametrize("case", ["ok", "missing", "wrong_org", "banned", "https", "no_token"])
async def test_probe_is_read_only_and_requires_staged_authority(staged, monkeypatch, case):
    from unittest.mock import MagicMock

    from hypermesh_service import host_registration_probe as probe

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://plane_runtime@postgres:5432/plane")
    monkeypatch.setenv("PLANE_TEST_MARKETPLACE_FIXTURE", f"{TENANT},{PRIMARY}")
    if case == "https":
        monkeypatch.setenv("HOST_IDENTITY_OWNER_URL", "https://other.invalid")
    if case == "no_token":
        monkeypatch.delenv("HOST_IDENTITY_OWNER_TOKEN")
    staged.override["banned"] = case == "banned"
    engine = AsyncMock()
    connect = MagicMock(return_value=engine)
    monkeypatch.setattr(probe, "create_async_engine", connect)
    sessions = MagicMock()
    session = AsyncMock()
    sessions.begin.return_value.__aenter__.return_value = session
    monkeypatch.setattr(probe, "async_sessionmaker", MagicMock(return_value=sessions))
    scope = AsyncMock()
    monkeypatch.setattr(probe, "set_current_tenant_id_guc", scope)
    member = identity_authority.HostMember(uuid4(), probe.EMAIL, True, SUBJECT, (uuid4(),), True)
    session.scalar.side_effect = [
        None if case == "missing" else member.id,
        SimpleNamespace(organization_id=uuid4() if case == "wrong_org" else UUID(PRIMARY)),
    ]
    monkeypatch.setattr(host_registration, "tenant_is_active", AsyncMock(return_value=True))
    monkeypatch.setattr(host_registration, "load_host_member", AsyncMock(return_value=member))
    if case == "ok":
        await probe.probe()
    else:
        with pytest.raises((ValueError, HTTPException)):
            await probe.probe()
    if case in {"https", "no_token"}:
        connect.assert_not_called()
    else:
        session.execute.assert_awaited_once()
        assert str(session.execute.await_args.args[0]) == "SET TRANSACTION READ ONLY"
        scope.assert_awaited_once_with(session, UUID(TENANT))
        engine.dispose.assert_awaited_once()
    assert len(staged.seen) == int(case in {"ok", "banned"})


@pytest.mark.parametrize("fail", [False, True])
async def test_probe_only_reports_fixed_marker(monkeypatch, capsys, fail):
    import asyncio

    from hypermesh_service import host_registration_probe as probe

    monkeypatch.setattr(probe.sys, "argv", ["host_registration_probe"])
    monkeypatch.setattr(probe, "probe", AsyncMock(side_effect=ValueError("private") if fail else None))
    assert await asyncio.to_thread(probe.main) == int(fail)
    output = capsys.readouterr()
    assert output.out == ("" if fail else "host-registration-authority-confirmed\n")
    assert output.err == ("host-registration-authority-unavailable\n" if fail else "")


@pytest.mark.parametrize("banned", [True, False])
async def test_startup_person_uses_bound_user_decision(staged, banned):
    from hypermesh_service import startup_lease

    staged.tenant = str(startup_lease.TENANT)
    staged.path = "startup-bans"
    staged.override["banned"] = banned
    assert await identity_authority.subject_banned(
        None, startup_lease.TENANT, users=(startup_lease.OWNER,)
    ) is banned
    body, = staged.seen
    assert body["tenant_id"] == staged.tenant
    assert body["users"] == [str(startup_lease.OWNER)]
    assert body["groups"] == body["devices"] == []


@pytest.mark.parametrize("case", ["tenant", "subject", "extra", "issuer", "group", "device"])
async def test_other_lookups_cannot_use_startup_bans(staged, monkeypatch, case):
    from hypermesh_service import startup_lease

    if case == "issuer":
        monkeypatch.setenv("KEYCLOAK_ISSUER", "https://other.invalid")
    users = [uuid4() if case == "subject" else startup_lease.OWNER]
    if case == "extra":
        users.append(uuid4())
    with pytest.raises(HTTPException) as exc:
        await identity_authority.subject_banned(
            None, uuid4() if case == "tenant" else startup_lease.TENANT, users=users,
            groups=[uuid4()] if case == "group" else [], devices=[uuid4()] if case == "device" else [],
        )
    assert exc.value.status_code == 503
    assert staged.seen == []


@pytest.mark.parametrize("blocked", [True, False])
async def test_lab_slot_ban_scope(staged, blocked):
    staged.path = "lab-bans"
    staged.override["banned"] = blocked
    device = uuid4()
    result = await identity_authority.subject_banned(
        None, UUID(TENANT), registration_org=UUID(PRIMARY), users=[UUID(SUBJECT)], devices=[device])
    assert result is blocked
    assert staged.seen[0]["devices"] == [str(device)]
    assert staged.seen[0]["users"] == [SUBJECT]


async def test_shared_runtime_uses_declared_owner_and_device_bans(staged, monkeypatch):
    from hypermesh_service import lab_controller, machine_identity, managed_lab_fixture

    alias = "agx64-1"
    tenant = UUID(TENANT)
    device = SimpleNamespace(id=uuid4(), tenant_id=tenant, host_org_id=UUID(PRIMARY),
                             serial=managed_lab_fixture.SHARED_SERIAL_PREFIX + alias,
                             host_name=alias, class_id="agx-large", role="host", host_type="model",
                             enrolled=True, archived_at=None, device_secret_hash=secrets.token_hex(32))
    session = object()
    monkeypatch.setenv("PLANE_TEST_MANAGED_LABS", '["agx64-1"]')
    monkeypatch.setenv("PLANE_TEST_LAB_CONTROLLER_SPKI", "configured")
    for module in (lab_controller, managed_lab_fixture):
        monkeypatch.setattr(module, "aliases", lambda: [alias])
    owner = AsyncMock(return_value=UUID(PRIMARY))
    monkeypatch.setattr(host_registration, "owner", owner)
    staged.path = "lab-bans"

    async def observe(digest):
        await machine_identity.legacy_snapshot(session, tenant, device, digest)

    with pytest.raises(HTTPException) as denied:
        await observe("wrong")
    assert denied.value.status_code == 401
    owner.assert_not_awaited()
    await observe(device.device_secret_hash)
    assert owner.await_args.args[:2] == (session, tenant)
    assert owner.await_args.args[2]["sub"] == SUBJECT
    assert staged.seen[0]["devices"] == [str(device.id)]
    assert staged.seen[0]["users"] == [SUBJECT]
    staged.override["banned"] = True
    with pytest.raises(HTTPException) as banned:
        await observe(device.device_secret_hash)
    assert banned.value.status_code == 403
    owner.return_value = uuid4()
    with pytest.raises(HTTPException) as foreign:
        await observe(device.device_secret_hash)
    assert foreign.value.status_code == 403
    assert len(staged.seen) == 2

    active = AsyncMock(return_value=False)
    monkeypatch.setattr(machine_identity, "tenant_is_active", active)
    device.host_org_id = uuid4()
    with pytest.raises(HTTPException) as ordinary:
        await observe(device.device_secret_hash)
    assert ordinary.value.status_code == 403
    active.assert_awaited_once_with(session, tenant)
