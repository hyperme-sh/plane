"""Current payout-proof owner authority on the existing host-registration rules."""

import uuid

import pytest
import test_host_registration_postgres as fixtures
from controlplane_api.config import settings
from controlplane_db.models import User

plane = fixtures.plane
account = fixtures.account
headers = fixtures.headers
pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_internal_control_ownership_rechecks_subject_binding_and_revocation(
    plane, monkeypatch
):
    client, maker = plane
    person = await account(maker)
    monkeypatch.setattr(settings, "hypermesh_internal_token", "control-owner-secret")
    path = "/api/v1/hypermesh/host-management/ownership"
    body = {"subject": person["subject"], "host_org_id": str(person["org_id"])}
    assert (
        await client.post(
            path, headers=headers(person, client="controlplane-frontend"), json=body
        )
    ).status_code == 401
    auth = {
        "X-Internal-Token": "control-owner-secret",
        "X-Tenant-ID": str(person["tenant_id"]),
    }
    response = await client.post(path, headers=auth, json=body)
    assert response.status_code == 200
    assert response.json()["member_id"] == str(person["member_id"])
    assert response.json()["subject"] == person["subject"]
    assert response.headers["cache-control"] == "no-store"
    assert (
        await client.post(
            path, headers=auth, json=body | {"host_org_id": str(uuid.uuid4())}
        )
    ).status_code == 403
    monkeypatch.setenv("PLANE_PAYMENT_READ_TOKEN", "payment-read-secret")
    read = {
        "Authorization": "Bearer payment-read-secret",
        "X-Payment-Owner-Read": "1",
        "X-Tenant-ID": str(person["tenant_id"]),
    }
    scoped_response = await client.post(path, headers=read, json=body)
    assert scoped_response.status_code == 200
    assert scoped_response.json()["member_id"] == str(person["member_id"])
    assert (await client.post(path, headers={**read, "Authorization": "Bearer wrong"}, json=body)).status_code == 401
    async with maker() as session:
        member = await session.get(User, person["member_id"])
        member.is_active = False
        await session.commit()
    denial = await client.post(path, headers=auth, json=body)
    assert denial.status_code == 403
    assert denial.json()["code"] == "host_owner_revoked"
    assert denial.json()["host_org_id"] == body["host_org_id"]
    assert denial.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_control_ownership_has_no_email_fallback_or_cross_tenant_scope(
    plane, monkeypatch
):
    client, maker = plane
    person = await account(maker, membership_subject=False)
    other = await account(maker)
    monkeypatch.setattr(settings, "hypermesh_internal_token", "control-owner-secret")
    auth = {
        "X-Internal-Token": "control-owner-secret",
        "X-Tenant-ID": str(person["tenant_id"]),
    }
    path = "/api/v1/hypermesh/host-management/ownership"
    body = {"subject": person["subject"], "host_org_id": str(person["org_id"])}
    assert (await client.post(path, headers=auth, json=body)).status_code == 403
    assert (
        await client.post(
            path,
            headers=auth,
            json={"subject": other["subject"], "host_org_id": str(other["org_id"])},
        )
    ).status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("loss", ["binding", "host_group", "ban"])
async def test_service_authenticated_scope_loss_is_typed_without_browser_tokens(
    plane, monkeypatch, loss, owner_bans
):
    from controlplane_db.models import UserGroupMembership
    from hypermesh_service.models import HostOrganizationBinding
    from sqlalchemy import delete

    client, maker = plane
    person = await account(maker)
    monkeypatch.setattr(settings, "hypermesh_internal_token", "control-owner-secret")
    path = "/api/v1/hypermesh/host-management/ownership"
    auth = {
        "X-Internal-Token": "control-owner-secret",
        "X-Tenant-ID": str(person["tenant_id"]),
    }
    body = {"subject": person["subject"], "host_org_id": str(person["org_id"])}
    assert (await client.post(path, headers=auth, json=body)).status_code == 200
    async with maker() as db:
        if loss == "binding":
            await db.execute(
                delete(HostOrganizationBinding).where(
                    HostOrganizationBinding.tenant_id == person["tenant_id"],
                    HostOrganizationBinding.keycloak_sub == person["subject"],
                )
            )
        elif loss == "host_group":
            await db.execute(
                delete(UserGroupMembership).where(
                    UserGroupMembership.tenant_id == person["tenant_id"],
                    UserGroupMembership.user_id == person["member_id"],
                )
            )
        await db.commit()
    if loss == "ban":
        owner_bans.add((person["tenant_id"], "user", person["member_id"]))
    response = await client.post(path, headers=auth, json=body)
    assert response.status_code == 403
    assert response.json()["code"] == "host_owner_revoked"
    assert response.json()["subject"] == person["subject"]
    invalid_service = await client.post(
        path, headers=auth | {"X-Internal-Token": "rotated-old-token"}, json=body
    )
    assert invalid_service.status_code == 401
    assert invalid_service.json().get("code") != "host_owner_revoked"
