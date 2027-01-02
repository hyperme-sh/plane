"""Host identity checks against the identity owner, not a dropped shared schema.

When ``tenants`` and ``users`` are installed in this database, the existing
tenancy readers stay in place. A plane-only schema validates the same facts
over the identity owner's HTTP interface. With neither the tables nor that
interface, authority-dependent operations fail closed.
"""
from __future__ import annotations

import os
import ssl
import uuid
from pathlib import Path
import re
from typing import Literal
from urllib.parse import urlsplit
from pydantic import AwareDatetime, BaseModel, ConfigDict, StrictBool
from dataclasses import dataclass

import httpx
from fastapi import HTTPException
from sqlalchemy import text

_OWNER_URL = 'IDENTITY_OWNER_URL'
_OWNER_TOKEN = 'IDENTITY_OWNER_TOKEN'


@dataclass(frozen=True)
class HostMember:
    id: uuid.UUID
    email: str
    is_active: bool
    keycloak_sub: str
    group_ids: tuple[uuid.UUID, ...] = ()
    host_group: bool = False


def owner_configured() -> bool:
    return bool(os.environ.get(_OWNER_URL, '').strip() and os.environ.get(_OWNER_TOKEN, '').strip())


class _OwnerMember(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: uuid.UUID
    email: str
    is_active: StrictBool
    keycloak_sub: str
    group_ids: list[uuid.UUID]
    host_group: StrictBool

class _OwnerFacts(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: Literal[1]
    request_id: uuid.UUID
    tenant_id: uuid.UUID
    operation: Literal['tenant-active','member','bans']
    observed_at: AwareDatetime
    active: StrictBool | None = None
    member: _OwnerMember | None = None
    banned: StrictBool | None = None


def _host_selected():
    return bool(os.environ.get('HOST_IDENTITY_OWNER_URL','') or os.environ.get('HOST_IDENTITY_OWNER_TOKEN_FILE',''))


def host_authority_transport() -> tuple[str, str, ssl.SSLContext]:
    url = os.environ.get("HOST_IDENTITY_OWNER_URL", "").strip().rstrip("/")
    target = urlsplit(url)
    if (
        target.scheme != "https"
        or not target.hostname
        or target.username is not None
        or target.password is not None
        or target.path
        or target.query
        or target.fragment
    ):
        raise ValueError("Verified HTTPS host authority origin required")
    token = Path(os.environ["HOST_IDENTITY_OWNER_TOKEN_FILE"]).read_text().strip()
    if not re.fullmatch("[a-f0-9]{64}", token):
        raise ValueError("Missing purpose credential")
    context = ssl.create_default_context(cafile=os.environ.get("USER_AUTHORITY_CA_FILE") or None)
    return url, token, context


def _test_ban_transport(tenant, organization, operation, payload):
    """Select a fixed User route for each declared TEST subject."""
    from hypermesh_service.credential_guard import check_strength, guard_credential
    from hypermesh_service.marketplace_fixture import PRIMARY, TENANT
    from hypermesh_service.startup_lease import ISSUER, OWNER, TENANT as STARTUP_TENANT

    if (
        os.getenv("HYPERMESH_DEPLOYMENT_TIER") != "test"
        or os.getenv("KEYCLOAK_ISSUER") != ISSUER
        or _host_selected()
        or operation != "bans"
    ):
        raise ValueError("Unexpected TEST ban lookup")
    if organization is None:
        if tenant != STARTUP_TENANT or payload != dict(users=[str(OWNER)], groups=[], devices=[]):
            raise ValueError("Unexpected TEST renter")
        path = "startup-bans"
    elif (str(tenant) == TENANT and str(organization) == PRIMARY
          and payload["users"] == ["b5c6ec59-ffbd-5516-b65d-90fa3c14a7e1"]
          and not payload["groups"] and len(payload["devices"]) == 1):
        path = "lab-bans"
    elif (
        str(tenant) != TENANT
        or str(organization) != PRIMARY
        or len(payload["users"]) != 2
        or payload["users"][1] != "b5c6ec59-ffbd-5516-b65d-90fa3c14a7e1"
        or not 1 <= len(payload["groups"]) <= 16
        or payload["devices"]
    ):
        raise ValueError("Unexpected TEST host registration")
    else:
        path = "bans"
    token = os.environ["HOST_IDENTITY_OWNER_TOKEN"]
    check_strength(token)
    guard_credential(token, "HOST_IDENTITY_OWNER_TOKEN")
    return "http://user:8000/api/v1/internal/host-authority/" + path, token, True


async def _host_lookup(tenant, operation, *, registration_org=None, **payload):
    try:
        staged = ((registration_org is not None or (operation == "bans" and not _host_selected()))
                  and os.getenv("HYPERMESH_DEPLOYMENT_TIER") == "test"
                  and "HOST_IDENTITY_OWNER_TOKEN" in os.environ)
        if staged:
            url, token, context = _test_ban_transport(tenant, registration_org, operation, payload)
        else:
            origin, token, context = host_authority_transport()
            url = origin + "/api/v1/internal/host-authority"
        request_id=uuid.uuid4()
        async with httpx.AsyncClient(timeout=8, follow_redirects=False, trust_env=False, verify=context) as client:
            response=await client.post(url,
                json={'version':1,'request_id':str(request_id),'tenant_id':str(tenant),'operation':operation,**payload},
                headers={'Authorization':'Bearer '+token,'X-Tenant-ID':str(tenant)})
            response.raise_for_status()
            data = response.json()
            if staged and (response.status_code != 200 or not isinstance(data, dict)
                           or set(data) != {"version", "request_id", "tenant_id", "operation", "observed_at", "banned"}
                           or type(data["version"]) is not int):
                raise ValueError("Unexpected TEST ban response")
            facts=_OwnerFacts.model_validate(data)
        if (facts.request_id!=request_id or facts.tenant_id!=tenant or facts.operation!=operation):
            raise ValueError('Owner response binding differs')
        required={'tenant-active':'active','member':'member','bans':'banned'}[operation]
        if required not in facts.model_fields_set:raise ValueError('Owner fact is missing')
        return facts
    except (KeyError, OSError, ValueError, TypeError, httpx.HTTPError, httpx.InvalidURL):
        raise HTTPException(503,'Host identity owner is unavailable') from None


async def current_tenant_activity(tenant_id: uuid.UUID) -> bool:
    """Only an affirmative live owner observation identifies an active tenant."""
    return (await _host_lookup(tenant_id, "tenant-active")).active is True


async def current_tenant_membership(
    tenant_id: uuid.UUID, subject: str
) -> tuple[bool, bool]:
    """Read active tenant and member facts from the current identity owner."""
    if not await current_tenant_activity(tenant_id):
        return False, False
    facts = await _host_lookup(tenant_id, "member", subject=subject)
    member = facts.member
    if member is None:
        return True, False
    if member.keycloak_sub != subject:
        raise HTTPException(503, "Host identity owner binding differs")
    return True, member.is_active


async def _has_relation(session, name: str) -> bool:
    return await session.scalar(text("SELECT CASE WHEN current_schema()='public' THEN to_regclass(:name) ELSE NULL END"), {'name': name}) is not None


async def _host_relation(session, name, tenant, subject):
    if os.getenv("HYPERMESH_DEPLOYMENT_TIER") == "test":
        from hypermesh_service.startup_capacity import HOST_SUBJECT, PRIMARY, TENANT
        from hypermesh_service.startup_lease import database

        if (tenant == TENANT and subject == HOST_SUBJECT
                and os.getenv("PLANE_TEST_HOST_OWNER") == HOST_SUBJECT
                and os.getenv("PLANE_TEST_MARKETPLACE_FIXTURE") == f"{TENANT},{PRIMARY}"):
            try:
                database(os.environ)
            except (KeyError, ValueError):
                raise HTTPException(503, "TEST registration database unavailable") from None
            # Never resolve an absent fixture through the public search path.
            found = await session.scalar(text("""
                SELECT current_schema() = 'plane_owner'
                   AND to_regclass(:qualified) IS NOT NULL
                   AND to_regclass(:qualified) = to_regclass(:name)
            """), {"qualified": "plane_owner." + name, "name": name})
            if found is not True:
                raise HTTPException(503, "TEST registration relation unavailable")
            return True
    return await _has_relation(session, name)


async def relation_present(session, name: str) -> bool:
    return await _has_relation(session, name)


async def _remote_grant(tenant_id, claims: dict):
    url = os.environ.get(_OWNER_URL, '').strip().rstrip('/')
    token = os.environ.get(_OWNER_TOKEN, '').strip()
    if not url or not token:
        return None
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
            response = await client.post(
                url + '/api/v1/internal/identity/tenant-switch',
                json={
                    'user': {'sub': str(claims.get('sub') or ''), 'email': claims.get('email')},
                    'tenant_id': str(tenant_id),
                },
                headers={'Authorization': 'Bearer ' + token},
            )
            if response.status_code in {401, 403, 503}:
                raise HTTPException(503, 'Identity owner is unavailable')
            response.raise_for_status()
            return response.json()
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError, TypeError):
        raise HTTPException(503, 'Identity owner is unavailable') from None


def _member_from_grant(grant, *, email: str | None, keycloak_sub: str | None) -> HostMember | None:
    if not isinstance(grant, dict) or not grant.get('user_id'):
        return None
    groups = grant.get('groups') or []
    if groups:
        # The pinned owner grant contains names, not the IDs required by the
        # ban contract. Never silently drop group-ban scope.
        raise HTTPException(503, 'Group ban authority is unavailable')
    role = str(grant.get('role_name') or '')
    host_group = role.lower() == 'host' or any(str(group).lower() == 'host' for group in groups)
    return HostMember(
        id=uuid.UUID(str(grant['user_id'])),
        email=email or '',
        is_active=True,
        keycloak_sub=str(keycloak_sub or ''),
        host_group=host_group,
    )


async def tenant_is_active(session, tenant_id, *, lock: bool = False, claims: dict | None = None):
    """Current owner observation; remote checks do not hold a foreign SQL lock."""
    if _host_selected():
        return (await _host_lookup(tenant_id,'tenant-active')).active
    if await _host_relation(session, 'tenants', tenant_id, (claims or {}).get('sub')):
        from controlplane_tenancy.tenant_registry import tenant_active
        return await tenant_active(session, tenant_id, lock=lock)
    if owner_configured():
        if not claims or not str(claims.get('sub') or '').strip():
            raise HTTPException(503, 'Tenant authority requires a verified subject')
        grant = await _remote_grant(tenant_id, claims)
        return None if grant is None else True
    raise HTTPException(503, 'Tenant authority is unavailable')


async def load_host_member(session, tenant_id, *, email: str | None = None,
                           keycloak_sub: str | None = None, all_groups: bool = False) -> HostMember | None:
    if _host_selected():
        if not keycloak_sub or not keycloak_sub.strip():
            raise HTTPException(503,'Verified membership subject is required')
        row=(await _host_lookup(tenant_id,'member',subject=keycloak_sub)).member
        if row is None:return None
        if row.keycloak_sub!=keycloak_sub:raise HTTPException(503,'Host identity owner binding differs')
        return HostMember(id=row.id,email=row.email,is_active=row.is_active,keycloak_sub=row.keycloak_sub,
                          group_ids=tuple(row.group_ids),host_group=row.host_group)
    if await _host_relation(session, 'users', tenant_id, keycloak_sub):
        from controlplane_tenancy.tenant_membership import (
            get_tenant_membership_row, get_tenant_role_group_ids,
        )
        row = await get_tenant_membership_row(
            session, tenant_id, email=email, keycloak_sub=keycloak_sub,
        )
        if row is None:
            return None
        groups = tuple(await get_tenant_role_group_ids(
            session, tenant_id, user_id=row.id, role='host',
        ))
        host_group = bool(groups)
        if all_groups:
            from controlplane_db.models import Group, UserGroupMembership
            from sqlalchemy import select
            groups = tuple(await session.scalars(
                select(UserGroupMembership.group_id)
                .join(Group, Group.id == UserGroupMembership.group_id)
                .where(UserGroupMembership.tenant_id == tenant_id,
                       UserGroupMembership.user_id == row.id,
                       Group.tenant_id == tenant_id)
            ))
        return HostMember(
            id=row.id, email=row.email, is_active=bool(row.is_active),
            keycloak_sub=row.keycloak_sub or '', group_ids=groups, host_group=host_group,
        )
    if owner_configured():
        return _member_from_grant(
            await _remote_grant(tenant_id, {'sub': keycloak_sub, 'email': email}),
            email=email, keycloak_sub=keycloak_sub,
        )
    raise HTTPException(503, 'Membership authority is unavailable')


async def subject_banned(session, tenant_id, *, users=(), groups=(), devices=(), registration_org=None) -> bool:
    facts = await _host_lookup(
        tenant_id, 'bans', registration_org=registration_org, users=[str(value) for value in users],
        groups=[str(value) for value in groups], devices=[str(value) for value in devices],
    )
    if facts.banned is None:
        raise HTTPException(503, 'Host ban authority is unavailable')
    return facts.banned

async def route_subject_banned(tenant_id: uuid.UUID, kind: Literal['device', 'user'], subject: uuid.UUID) -> bool:
    """Check temporary Plane bans and the current owner decision."""
    from api.domain.operator.bans import ban_book

    if ban_book().active_row(tenant_id, kind, subject) is not None:
        return True
    if kind == 'device':
        return await subject_banned(None, tenant_id, devices=(subject,))
    return await subject_banned(None, tenant_id, users=(subject,))
