"""Identity checks do not require the removed shared tables."""
import uuid

import pytest

from hypermesh_service.identity_authority import load_host_member, tenant_is_active


class _Session:
    def __init__(self):
        self.statements = []

    async def scalar(self, statement, params=None):
        sql = str(statement)
        self.statements.append(sql)
        if 'to_regclass' in sql:
            return None
        raise AssertionError(sql)


@pytest.mark.asyncio
async def test_plane_only_schema_fails_closed_without_authorities(monkeypatch, real_host_authority):
    from fastapi import HTTPException
    from hypermesh_service.identity_authority import subject_banned
    monkeypatch.delenv('IDENTITY_OWNER_URL', raising=False)
    monkeypatch.delenv('IDENTITY_OWNER_TOKEN', raising=False)
    session, tenant = _Session(), uuid.uuid4()
    for check in (tenant_is_active(session, tenant),
                  load_host_member(session, tenant, keycloak_sub=str(uuid.uuid4())),
                  subject_banned(session, tenant, devices=(uuid.uuid4(),))):
        with pytest.raises(HTTPException) as exc:
            await check
        assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_configured_identity_owner_is_asked_instead_of_local_tables(monkeypatch):
    seen = {}

    class _Response:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {'user_id': seen['user'], 'role_name': 'host', 'groups': [], 'permissions': []}

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            seen['url'] = url
            seen['json'] = json
            return _Response()

    user = str(uuid.uuid4())
    seen['user'] = user
    monkeypatch.setenv('IDENTITY_OWNER_URL', 'http://identity.example')
    monkeypatch.setenv('IDENTITY_OWNER_TOKEN', 'owner-token')
    monkeypatch.setattr('hypermesh_service.identity_authority.httpx.AsyncClient', _Client)
    session = _Session()
    member = await load_host_member(session, uuid.uuid4(), email='host@example.com', keycloak_sub=str(uuid.uuid4()))
    assert member.id == uuid.UUID(user) and member.host_group
    assert seen['url'].endswith('/api/v1/internal/identity/tenant-switch')
    assert all('FROM users' not in sql for sql in session.statements)


@pytest.mark.asyncio
async def test_tenant_check_passes_verified_subject_and_rejects_anonymous_lookup(monkeypatch):
    from fastapi import HTTPException
    seen = []
    async def grant(tenant, claims):
        seen.append(claims)
        return {'user_id': str(uuid.uuid4())} if claims['sub'] == 'verified' else None
    monkeypatch.setenv('IDENTITY_OWNER_URL', 'https://identity.example')
    monkeypatch.setenv('IDENTITY_OWNER_TOKEN', 'token')
    monkeypatch.setattr('hypermesh_service.identity_authority._remote_grant', grant)
    tenant, session = uuid.uuid4(), _Session()
    assert await tenant_is_active(session, tenant, claims={'sub': 'verified'}) is True
    assert await tenant_is_active(session, tenant, claims={'sub': 'revoked'}) is None
    with pytest.raises(HTTPException) as exc:
        await tenant_is_active(session, tenant)
    assert exc.value.status_code == 503
    assert seen == [{'sub': 'verified'}, {'sub': 'revoked'}]


def test_remote_group_names_cannot_silently_omit_group_bans():
    from fastapi import HTTPException
    from hypermesh_service.identity_authority import _member_from_grant
    with pytest.raises(HTTPException) as exc:
        _member_from_grant({'user_id': str(uuid.uuid4()), 'role_name': 'host', 'groups': ['host']},
                           email=None, keycloak_sub='verified')
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_phone_group_scope_includes_non_host_memberships(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from hypermesh_service import identity_authority as authority
    from controlplane_tenancy import tenant_membership
    tenant, user, group = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    monkeypatch.setattr(authority, '_host_selected', lambda: False)
    monkeypatch.setattr(authority, '_has_relation', AsyncMock(return_value=True))
    monkeypatch.setattr(tenant_membership, 'get_tenant_membership_row', AsyncMock(
        return_value=SimpleNamespace(id=user, email='owner@example.com', is_active=True, keycloak_sub='owner')))
    monkeypatch.setattr(tenant_membership, 'get_tenant_role_group_ids', AsyncMock(return_value=[]))
    session = SimpleNamespace(scalars=AsyncMock(return_value=[group]))
    member = await authority.load_host_member(session, tenant, keycloak_sub='owner', all_groups=True)
    assert member.group_ids == (group,) and not member.host_group
    query = session.scalars.await_args.args[0]
    compiled = query.compile()
    assert set(compiled.params.values()) == {tenant, user}
    assert 'lower(' not in str(query)
    session.scalars.reset_mock()
    host = await authority.load_host_member(session, tenant, keycloak_sub='owner')
    assert host.group_ids == () and not host.host_group
    session.scalars.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["tenants", "users"])
async def test_leaser_reads_only_declared_test_owner_schema(monkeypatch, name):
    from unittest.mock import AsyncMock
    from fastapi import HTTPException
    from hypermesh_service import identity_authority as authority
    from hypermesh_service.startup_capacity import HOST_SUBJECT, PRIMARY, TENANT
    from hypermesh_service.startup_lease import ISSUER

    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://plane_runtime@postgres:5432/plane")
    monkeypatch.setenv("KEYCLOAK_ISSUER", ISSUER)
    monkeypatch.setenv("PLANE_TEST_HOST_OWNER", HOST_SUBJECT)
    monkeypatch.setenv("PLANE_TEST_MARKETPLACE_FIXTURE", f"{TENANT},{PRIMARY}")
    legacy = AsyncMock(return_value=False)
    monkeypatch.setattr(authority, "_has_relation", legacy)
    session = AsyncMock()
    session.scalar.return_value = True
    check = authority._host_relation
    assert await check(session, name, TENANT, HOST_SUBJECT)
    assert session.scalar.await_args.args[1] == {"qualified": "plane_owner." + name, "name": name}
    session.scalar.return_value = False
    with pytest.raises(HTTPException) as error:
        await check(session, name, TENANT, HOST_SUBJECT)
    assert error.value.status_code == 503
    legacy.assert_not_awaited()
    assert not await check(session, name, uuid.uuid4(), HOST_SUBJECT)
    assert not await check(session, name, TENANT, "other")
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "production")
    assert not await check(session, name, TENANT, HOST_SUBJECT)
    assert session.scalar.await_count == 2
