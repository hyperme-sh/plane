"""Only a host's organization, or host support, creates and retires it.

Device creation, enroll tokens and de-enroll check the caller's durable host
grant against the device's host_org_id. Enrollment through a token can then
only replace a host of the organization that issued the token.
"""

from __future__ import annotations

from datetime import UTC, datetime

import base64
import secrets
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError

from conftest import as_operator, internal_settle_headers, tenant_session_headers
from hypermesh_service.domain.models import Lease, LeaseKind, LeaseStatus
from hypermesh_service import device_access
from hypermesh_service import machine_identity as mi

pytestmark = pytest.mark.asyncio
# The durable lookup, kept before the host_grants fixture replaces it.
durable_lookup = device_access.session_host_org


def _body(org: uuid.UUID) -> dict:
    return {
        "class_id": "nx-volume",
        "host_org_id": str(org),
        "serial": "OWNED-" + secrets.token_hex(4),
        "path_a": {
            "sku": "Super J4012",
            "vendor": "Seeed",
            "module": "Orin NX 16GB",
            "intake_result": "accepted",
            "identity": "owned-" + secrets.token_hex(4),
        },
    }


@pytest.fixture
def owners(host_grants, tenant_a):
    """Two host organizations, each with its own signed-in owner."""

    made = {}
    for name in ("a", "b"):
        sub, org = str(uuid.uuid4()), uuid.uuid4()
        host_grants[sub] = org
        made[name] = (org, tenant_session_headers(tenant_a, sub=sub, extra_roles=["host"]))
    return made


@pytest.fixture(autouse=True)
def authority(monkeypatch):
    revoked = []

    async def relay(tenant_id, operation, payload, **kwargs):
        revoked.append(payload["device_id"])
        return {"revoked": True, "connections_disabled": 0}

    monkeypatch.setattr(mi, "authority", relay)
    monkeypatch.delenv("AIUDITOR_IDENTITY_AUTHORITIES", raising=False)
    monkeypatch.setenv("AIUDITOR_SERVICE_URL", "https://aiuditor.invalid")
    monkeypatch.setenv("AIUDITOR_INTERNAL_TOKEN", "placeholder-not-a-credential")
    return revoked


async def _create(client, headers, org):
    return await client.post("/api/v1/hypermesh/devices", headers=headers, json=_body(org))


async def _enroll(client, headers, org, name):
    created = await _create(client, headers, org)
    assert created.status_code == 201, created.text
    return await client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers={"X-Tenant-ID": headers["X-Tenant-ID"]},
        json={
            "enroll_token": created.json()["issued_enroll_token"],
            "host_name": name,
            "wg_public_key": base64.b64encode(secrets.token_bytes(32)).decode(),
        },
    )


async def _enrolled(client, headers, device_id) -> bool:
    listed = await client.get("/api/v1/hypermesh/devices", headers=headers)
    assert listed.status_code == 200, listed.text
    rows = {row["id"]: row for row in listed.json()}
    return device_id in rows and rows[device_id]["enrolled"] is True


async def test_owner_creates_devices_only_for_their_organization(http_client, owners):
    org_a, headers_a = owners["a"]
    org_b, _ = owners["b"]
    own = await _create(http_client, headers_a, org_a)
    assert own.status_code == 201, own.text
    assert own.json()["host_org_id"] == str(org_a)
    other = await _create(http_client, headers_a, org_b)
    assert other.status_code == 403, other.text


async def test_second_org_registers_without_naming_an_org(http_client, tenant_a, owners):
    """The dashboard omits host_org_id; another org's hosts listed first don't matter."""

    org_a, headers_a = owners["a"]
    org_b, headers_b = owners["b"]
    assert (await _create(http_client, headers_a, org_a)).status_code == 201
    listed = await http_client.get("/api/v1/hypermesh/devices?view=portal", headers=headers_b)
    assert listed.status_code == 200
    assert listed.json() == []
    body = _body(org_b)
    del body["host_org_id"]
    created = await http_client.post("/api/v1/hypermesh/devices", headers=headers_b, json=body)
    assert created.status_code == 201, created.text
    assert created.json()["host_org_id"] == str(org_b)
    mine = await http_client.get("/api/v1/hypermesh/host-org", headers=headers_b)
    assert mine.json() == {"host_org_id": str(org_b), "fleet_wide": False}


async def test_callers_without_a_host_org_must_name_one(http_client, tenant_a, host_grants):
    support_sub = str(uuid.uuid4())
    support = tenant_session_headers(
        tenant_a, sub=support_sub, extra_roles=["admin"], permissions=["operator:support"]
    )
    body = _body(uuid.uuid4())
    del body["host_org_id"]
    for headers in (support, internal_settle_headers(tenant_a)):
        refused = await http_client.post("/api/v1/hypermesh/devices", headers=headers, json=body)
        assert refused.status_code == 422, refused.text
        mine = await http_client.get("/api/v1/hypermesh/host-org", headers=headers)
        assert mine.json() == {"host_org_id": None, "fleet_wide": True}
    own = uuid.uuid4()
    host_grants[support_sub] = own
    body["serial"] = "OWNED-" + secrets.token_hex(4)
    created = await http_client.post("/api/v1/hypermesh/devices", headers=support, json=body)
    assert created.status_code == 201, created.text
    assert created.json()["host_org_id"] == str(own)


async def test_session_without_a_host_grant_cannot_create_devices(http_client, tenant_a, owners):
    org_a, _ = owners["a"]
    stranger = tenant_session_headers(tenant_a, sub=str(uuid.uuid4()))
    refused = await _create(http_client, stranger, org_a)
    assert refused.status_code == 403, refused.text


async def test_machine_credentials_cannot_create_devices(http_client, tenant_a, owners):
    org_a, _ = owners["a"]
    for bearer in ("hm_dev_" + secrets.token_urlsafe(24), "hm_msi_" + secrets.token_urlsafe(24)):
        refused = await _create(
            http_client, {"X-Tenant-ID": str(tenant_a), "Authorization": f"Bearer {bearer}"}, org_a
        )
        assert refused.status_code == 401, refused.text


async def test_host_support_and_internal_callers_create_for_any_organization(
    http_client, tenant_a, tenant_headers, owners
):
    org_a, _ = owners["a"]
    support = await _create(http_client, as_operator(tenant_headers), org_a)
    assert support.status_code == 201, support.text
    internal = await _create(http_client, internal_settle_headers(tenant_a), org_a)
    assert internal.status_code == 201, internal.text


async def test_console_access_alone_is_not_host_support(http_client, tenant_a, owners):
    org_a, headers_a = owners["a"]
    console = tenant_session_headers(
        tenant_a, sub=str(uuid.uuid4()), extra_roles=["admin"], permissions=["operator:console"]
    )
    assert (await _create(http_client, console, org_a)).status_code == 403
    device = (await _create(http_client, headers_a, org_a)).json()["id"]
    for action in ("enroll-token", "deenroll"):
        refused = await http_client.post(f"/api/v1/hypermesh/devices/{device}/{action}", headers=console)
        assert refused.status_code == 403, (action, refused.text)


async def test_only_the_owner_issues_enroll_tokens(http_client, owners):
    org_a, headers_a = owners["a"]
    _, headers_b = owners["b"]
    created = await _create(http_client, headers_a, org_a)
    device = created.json()["id"]
    url = f"/api/v1/hypermesh/devices/{device}/enroll-token"
    refused = await http_client.post(url, headers=headers_b)
    assert refused.status_code == 403, refused.text
    issued = await http_client.post(url, headers=headers_a)
    assert issued.status_code == 200, issued.text
    assert issued.json()["enroll_token"]


async def test_only_the_owner_or_an_admin_retires_a_host(
    http_client, tenant_headers, owners, authority
):
    org_a, headers_a = owners["a"]
    _, headers_b = owners["b"]
    first = await _enroll(http_client, headers_a, org_a, "owned-" + secrets.token_hex(4))
    assert first.status_code == 200, first.text
    device = first.json()["device_id"]
    url = f"/api/v1/hypermesh/devices/{device}/deenroll"

    refused = await http_client.post(url, headers=headers_b)
    assert refused.status_code == 403, refused.text
    assert authority == []
    assert await _enrolled(http_client, headers_a, device)

    retired = await http_client.post(url, headers=headers_a)
    assert retired.status_code == 200, retired.text
    assert retired.json()["enrolled"] is False
    assert authority == [device]

    second = await _enroll(http_client, headers_a, org_a, "owned-" + secrets.token_hex(4))
    other = second.json()["device_id"]
    by_admin = await http_client.post(
        f"/api/v1/hypermesh/devices/{other}/deenroll", headers=as_operator(tenant_headers)
    )
    assert by_admin.status_code == 200, by_admin.text


async def test_unknown_device_is_still_not_found(http_client, owners):
    _, headers_a = owners["a"]
    missing = await http_client.post(
        f"/api/v1/hypermesh/devices/{uuid.uuid4()}/deenroll", headers=headers_a
    )
    assert missing.status_code == 404


async def test_enroll_token_never_replaces_another_organizations_host(
    http_client, tenant_headers, owners, authority
):
    org_a, headers_a = owners["a"]
    org_b, headers_b = owners["b"]
    name = "owned-" + secrets.token_hex(4)
    first = await _enroll(http_client, headers_a, org_a, name)
    assert first.status_code == 200, first.text
    # Owner B can only issue tokens for B's devices; reusing A's host name
    # does not retire A's host.
    taken = await _enroll(http_client, headers_b, org_b, name)
    assert taken.status_code == 409, taken.text
    assert authority == []
    assert await _enrolled(http_client, headers_a, first.json()["device_id"])

    # The same owner replaces its own install.
    second = await _enroll(http_client, headers_a, org_a, name)
    assert second.status_code == 200, second.text
    assert authority == [first.json()["device_id"]]
    assert not await _enrolled(http_client, headers_a, first.json()["device_id"])
    assert await _enrolled(http_client, headers_a, second.json()["device_id"])


async def test_owner_lookup_failure_is_retryable(monkeypatch, tenant_a):
    import controlplane_tenancy.db_session as db_session

    def broken():
        raise SQLAlchemyError("database unavailable")

    monkeypatch.setattr(db_session, "get_session_maker", broken)
    with pytest.raises(HTTPException) as error:
        await durable_lookup(tenant_a, {"sub": str(uuid.uuid4())})
    assert error.value.status_code == 503


async def test_host_workloads_only_list_callers_enrolled_hosts(http_client, owners, app, tenant_a):
    org_a, headers_a = owners["a"]
    org_b, headers_b = owners["b"]
    assert (await _enroll(http_client, headers_a, org_a, "host-a")).is_success
    assert (await _enroll(http_client, headers_b, org_b, "host-b")).is_success
    store = app.state.hm_store
    devices = {d.host_name: d for d in store.devices_for(tenant_a).values()}
    for name, status in [("host-a", LeaseStatus.ACTIVE), ("host-a", LeaseStatus.PAID),
                         ("host-a", LeaseStatus.STARTING), ("host-a", LeaseStatus.ENDED),
                         ("host-b", LeaseStatus.ACTIVE)]:
        device = devices[name]
        lease = Lease(id=uuid.uuid4(), tenant_id=tenant_a, kind=LeaseKind.P2_LOADED_MODEL,
                      status=status, renter_user_id=uuid.uuid4(), class_id=device.class_id,
                      device_id=device.id, host_org_id=device.host_org_id,
                      created_at=datetime.now(UTC), reserved_hours=1)
        store.leases_for(tenant_a)[lease.id] = lease
    response = await http_client.get("/api/v1/hypermesh/host-org/workloads", headers=headers_a)
    assert response.is_success
    [row] = response.json()
    assert row == {"device_id": row["device_id"], "host_name": "host-a", "running": 1, "awaiting_start": 2}

async def test_host_inventory_is_scoped_before_projection(http_client, owners, tenant_a):
    for org, headers in owners.values():
        assert (await _create(http_client, headers, org)).is_success
    path = "/api/v1/hypermesh/host-org/devices"
    for org, headers in owners.values():
        response = await http_client.get(path, headers=headers)
        assert response.is_success
        [device] = response.json()
        assert device["host_org_id"] == str(org)
        assert "issued_enroll_token" not in device
    assert (await http_client.get(path, headers=internal_settle_headers(tenant_a))).json() == []

async def test_device_reads_are_private_to_host_org(http_client, owners):
    devices = {}
    for name, (org, headers) in owners.items():
        response = await _create(http_client, headers, org)
        assert response.status_code == 201
        devices[name] = response.json()["id"]
    for name, (org, headers) in owners.items():
        for query in ("", "?view=portal"):
            listed = await http_client.get("/api/v1/hypermesh/devices" + query, headers=headers)
            assert listed.status_code == 200
            assert [row["id"] for row in listed.json()] == [devices[name]]
        for owner, device in devices.items():
            for suffix in ("", "/path-b/runs"):
                detail = await http_client.get(f"/api/v1/hypermesh/devices/{device}{suffix}", headers=headers)
                assert detail.status_code == (200 if owner == name else 404)
