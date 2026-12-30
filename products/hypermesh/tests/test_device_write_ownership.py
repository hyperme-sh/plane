"""Host write routes use the same ownership check as device creation.

PATCH /devices/{id}, POST /jobs (every job kind, including sell pause and
resume) and POST /host-certification/devices/{id}/clear-hold accept the host's
organization, host support (operator:support), purpose=service automation and
the internal token. Another organization gets 403 and an unknown device 404.
Routes the host agent calls with its own credential are unchanged.
"""

from __future__ import annotations

import secrets
import uuid

import pytest

from conftest import as_operator, internal_settle_headers, tenant_session_headers


pytestmark = pytest.mark.asyncio
JOBS = "/api/v1/hypermesh/jobs"


def _body(org: uuid.UUID) -> dict:
    return {
        "class_id": "nx-volume",
        "host_org_id": str(org),
        "serial": "WRITE-" + secrets.token_hex(4),
        "path_a": {
            "sku": "Super J4012",
            "vendor": "Seeed",
            "module": "Orin NX 16GB",
            "intake_result": "accepted",
            "identity": "write-" + secrets.token_hex(4),
        },
    }


@pytest.fixture
def owners(host_grants, tenant_a):
    made = {}
    for name in ("a", "b"):
        sub, org = str(uuid.uuid4()), uuid.uuid4()
        host_grants[sub] = org
        made[name] = (org, tenant_session_headers(tenant_a, sub=sub, extra_roles=["host"]))
    return made


@pytest.fixture
async def device(http_client, owners):
    org_a, headers_a = owners["a"]
    created = await http_client.post("/api/v1/hypermesh/devices", headers=headers_a, json=_body(org_a))
    assert created.status_code == 201, created.text
    return created.json()["id"]


def _support(tenant_a, *permissions):
    return tenant_session_headers(
        tenant_a, sub=str(uuid.uuid4()), extra_roles=["admin"],
        permissions=["operator:support", *permissions],
    )


async def test_site_binding_is_owner_only(http_client, tenant_a, owners, device):
    _, headers_a = owners["a"]
    _, headers_b = owners["b"]
    url = f"/api/v1/hypermesh/devices/{device}"
    refused = await http_client.patch(url, headers=headers_b, json={"site_id": "site-b"})
    assert refused.status_code == 403, refused.text
    bound = await http_client.patch(url, headers=headers_a, json={"site_id": "site-a"})
    assert bound.status_code == 200, bound.text
    assert bound.json()["site_id"] == "site-a"
    for headers in (_support(tenant_a), internal_settle_headers(tenant_a)):
        again = await http_client.patch(url, headers=headers, json={"site_id": "site-a"})
        assert again.status_code == 200, again.text
    missing = await http_client.patch(
        f"/api/v1/hypermesh/devices/{uuid.uuid4()}", headers=headers_a, json={"site_id": "site-x"}
    )
    assert missing.status_code == 404


@pytest.mark.parametrize(
    "job",
    [
        {"kind": "sell_pause"},
        {"kind": "sell_pause", "resume": True},
        {"kind": "path_b"},
        {"kind": "compact_cert"},
        {"kind": "instance_check"},
        {"kind": "lease_stop", "lease_id": "00000000-0000-4000-8000-000000000000"},
        {"kind": "lease_start", "lease_id": "00000000-0000-4000-8000-000000000000"},
    ],
    ids=lambda job: job["kind"] + ("_resume" if job.get("resume") else ""),
)
async def test_another_organization_cannot_enqueue_jobs(http_client, owners, device, job):
    _, headers_b = owners["b"]
    refused = await http_client.post(JOBS, headers=headers_b, json={"device_id": device, **job})
    assert refused.status_code == 403, refused.text


@pytest.mark.parametrize("job", [{"kind": "sell_pause"}, {"kind": "sell_pause", "resume": True}])
async def test_owner_pauses_and_resumes_selling(http_client, owners, device, job):
    _, headers_a = owners["a"]
    created = await http_client.post(JOBS, headers=headers_a, json={"device_id": device, **job})
    assert created.status_code == 201, created.text
    assert created.json()["kind"] == "sell_pause"


async def test_owner_reaches_lease_checks(http_client, owners, device):
    _, headers_a = owners["a"]
    # Past the ownership check, an unknown lease is still a lease error.
    stopped = await http_client.post(
        JOBS, headers=headers_a,
        json={"device_id": device, "kind": "lease_stop", "lease_id": str(uuid.uuid4())},
    )
    assert stopped.status_code == 404
    assert stopped.json()["detail"] == "Lease not found"


async def test_only_human_host_support_can_change_selling_for_any_owner(
    http_client, tenant_a, tenant_headers, device
):
    for job in ({"kind": "sell_pause"}, {"kind": "sell_pause", "resume": True}):
        body = {"device_id": device, **job}
        refused = await http_client.post(JOBS, headers=internal_settle_headers(tenant_a), json=body)
        assert refused.status_code == 403, refused.text
        created = await http_client.post(JOBS, headers=as_operator(tenant_headers), json=body)
        assert created.status_code == 201, created.text


def _api_key(tenant_a, purpose):
    from controlplane_identity.security.api_key_exchange_jwt import mint_api_key_session_jwt

    token = mint_api_key_session_jwt(
        key_record_id=uuid.uuid4(), tenant_id=tenant_a, scopes=[], purpose=purpose
    )
    return {"X-Tenant-ID": str(tenant_a), "Authorization": f"Bearer {token}"}


async def test_service_api_keys_write_and_other_purposes_cannot(http_client, tenant_a, device):
    service = _api_key(tenant_a, "service")
    for job in ({"kind": "sell_pause"}, {"kind": "sell_pause", "resume": True}):
        refused = await http_client.post(JOBS, headers=service, json={"device_id": device, **job})
        assert refused.status_code == 403, refused.text
    bound = await http_client.patch(
        f"/api/v1/hypermesh/devices/{device}", headers=service, json={"site_id": "site-svc"}
    )
    assert bound.status_code == 200, bound.text
    other = _api_key(tenant_a, "chat")
    refused = await http_client.post(JOBS, headers=other, json={"device_id": device, "kind": "sell_pause"})
    assert refused.status_code == 403, refused.text


async def test_console_access_alone_cannot_enqueue(http_client, tenant_a, device):
    console = tenant_session_headers(
        tenant_a, sub=str(uuid.uuid4()), extra_roles=["admin"], permissions=["operator:console"]
    )
    refused = await http_client.post(
        JOBS, headers=console, json={"device_id": device, "kind": "sell_pause", "resume": True}
    )
    assert refused.status_code == 403, refused.text


async def test_unknown_device_job_is_not_found(http_client, owners):
    _, headers_a = owners["a"]
    missing = await http_client.post(
        JOBS, headers=headers_a, json={"device_id": str(uuid.uuid4()), "kind": "sell_pause"}
    )
    assert missing.status_code == 404


async def test_machine_credentials_cannot_use_operator_doors(http_client, tenant_a, device):
    bearer = {"X-Tenant-ID": str(tenant_a), "Authorization": "Bearer hm_dev_" + secrets.token_urlsafe(24)}
    assert (await http_client.post(JOBS, headers=bearer, json={"device_id": device, "kind": "sell_pause"})).status_code == 401
    assert (await http_client.patch(f"/api/v1/hypermesh/devices/{device}", headers=bearer, json={"site_id": "site-x"})).status_code == 401


@pytest.mark.parametrize("first", ["leaser", "admin"])
async def test_selling_holds_release_independently(app, http_client, tenant_a, owners, device, first):
    base = f"/api/v1/hypermesh/devices/{device}"
    resolver = tenant_session_headers(tenant_a, sub=str(uuid.uuid4()), extra_roles=[],
                                      permissions=["operator:resolve"])
    actors = {"leaser": owners["a"][1], "admin": resolver}
    denied = await http_client.put(f"/api/v1/hypermesh/devices/{device}/selling-holds/leaser/true",
                                   headers=resolver)
    assert denied.status_code == 403
    store = app.state.hm_store
    key = uuid.UUID(device)
    original = store.devices_for(tenant_a)[key]
    for authority, headers in actors.items():
        response = await http_client.put(f"{base}/selling-holds/{authority}/true", headers=headers)
        assert response.status_code == 200, response.text
    refused = await http_client.put(f"{base}/selling-holds/admin/false", headers=actors["leaser"])
    assert refused.status_code == 403
    # A stale device snapshot, including its reported posture, cannot clear either hold.
    store.devices_for(tenant_a)[key] = original
    loaded = store.devices_for(tenant_a)[key]
    assert loaded.admin_selling_hold and loaded.leaser_selling_hold
    other = "admin" if first == "leaser" else "leaser"
    response = await http_client.put(f"{base}/selling-holds/{first}/false", headers=actors[first])
    assert response.json() == {first: False, other: True}
    assert store.devices_for(tenant_a)[key].selling_held
    response = await http_client.put(f"{base}/selling-holds/{other}/false", headers=actors[other])
    assert response.json() == {"admin": False, "leaser": False}
    restored = store.devices_for(tenant_a)[key]
    assert not restored.selling_held and restored.sell_state == original.sell_state


async def test_private_choice_requires_human_owner_and_survives_heartbeat(app, http_client, tenant_a, owners, device):
    owner = owners["a"][1]
    path = f"/api/v1/hypermesh/devices/{device}/private"
    assert (await http_client.get(path, headers=owner)).json() == {"private": False}
    for stranger in (owners["b"][1], _support(tenant_a, "operator:support")):
        assert (await http_client.get(path, headers=stranger)).status_code == 403
        assert (await http_client.put(path + "/true", headers=stranger)).status_code == 403
    store = app.state.hm_store
    key = uuid.UUID(device)
    stale = store.devices_for(tenant_a)[key]
    assert (await http_client.put(path + "/true", headers=owner)).json() == {"private": True}
    store.devices_for(tenant_a)[key] = stale
    for held in (True, False):
        store._persist.set_selling_hold(tenant_a, key, "leaser", held)
        assert store.devices_for(tenant_a)[key].private_host
        assert (await http_client.get(path, headers=owner)).json() == {"private": True}
    assert (await http_client.put(path + "/false", headers=owner)).json() == {"private": False}
    assert not store.devices_for(tenant_a)[key].private_host
