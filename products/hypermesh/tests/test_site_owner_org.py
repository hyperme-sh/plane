"""Each site has an owner organization.

Minting or revoking a site token needs the owner organization or host support
(operator:support, purpose=service, internal token). A device binds only to a
site its organization owns. A site token acts only on devices of the owner
organization. A site with no owner accepts tokens minted by host support only,
and its existing tokens act only while one organization is bound to it.
"""

from __future__ import annotations

import importlib.util
import logging
import secrets
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from conftest import internal_settle_headers, tenant_session_headers
from hypermesh_service.domain.models import Site

pytestmark = pytest.mark.asyncio
API = "/api/v1/hypermesh"





def _device_body(org: uuid.UUID) -> dict:
    return {
        "class_id": "nx-volume",
        "host_org_id": str(org),
        "serial": "SITE-" + secrets.token_hex(4),
        "path_a": {
            "sku": "Super J4012",
            "vendor": "Seeed",
            "module": "Orin NX 16GB",
            "intake_result": "accepted",
            "identity": "site-" + secrets.token_hex(4),
        },
    }


def _support(tenant_id):
    return tenant_session_headers(
        tenant_id, sub=str(uuid.uuid4()), extra_roles=["admin"], permissions=["operator:support"]
    )


def _service(tenant_id):
    from controlplane_identity.security.api_key_exchange_jwt import mint_api_key_session_jwt

    token = mint_api_key_session_jwt(
        key_record_id=uuid.uuid4(), tenant_id=tenant_id, scopes=[], purpose="service"
    )
    return {"X-Tenant-ID": str(tenant_id), "Authorization": f"Bearer {token}"}


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def owners(host_grants, tenant_a, monkeypatch):
    from hypermesh_service import sites

    made = {}
    for name in ("a", "b"):
        sub, org = str(uuid.uuid4()), uuid.uuid4()
        host_grants[sub] = org
        made[name] = (org, tenant_session_headers(tenant_a, sub=sub, extra_roles=["host"]))
    known = {(tenant_a, org) for org, _ in made.values()}

    async def host_organization_in_tenant(store, tenant_id, org_id):
        return (tenant_id, org_id) in known

    monkeypatch.setattr(sites, "host_organization_in_tenant", host_organization_in_tenant)
    return made


@pytest.fixture
async def devices(http_client, owners):
    made = {}
    for name, (org, headers) in owners.items():
        created = await http_client.post(f"{API}/devices", headers=headers, json=_device_body(org))
        assert created.status_code == 201, created.text
        made[name] = uuid.UUID(created.json()["id"])
    return made


def _ticket_body(site_id: str) -> dict:
    return {
        "schema": "fyber.auditor.ticket/v0",
        "site_id": site_id,
        "trace_id": str(uuid.uuid4()),
        "receipt_id": str(uuid.uuid4()),
        "held_call_id": str(uuid.uuid4()),
        "reason_code": "rate_limit_hold",
        "severity": "high",
        "text_redacted": "hold_human ip=203.0.113.50",
        "display": {
            "tool": "firewall.block_ip",
            "subject": {"kind": "ip", "value": "203.0.113.50"},
            "ttl_s": 86400,
        },
    }


def _grant_body(site_id: str) -> dict:
    return {
        "schema": "fyber.privilege_grant/v0",
        "site_id": site_id,
        "incident_id": str(uuid.uuid4()),
        "trace_id": str(uuid.uuid4()),
        "requested_at": "2026-09-07T15:00:00Z",
        "requested_by": {"kind": "automation", "id": "brewnix-policy/v0"},
        "reason_redacted": "ir elevation for a brute-force hold",
        "asks": [{"kind": "tool_allowlist_add", "tools": ["notify.operator"]}],
        "rails_profile_requested": "ir_elevated",
        "ttl_s_requested": 14400,
        "blast_radius": "site",
    }


def _store(app):
    return app.state.hm_store


def _bind_directly(app, tenant_id, device_id, site_id):
    """A binding written before sites had owners."""

    devices = _store(app).devices_for(tenant_id)
    devices[device_id] = devices[device_id].model_copy(update={"site_id": site_id})


async def _mint(http_client, headers, site_id):
    return await http_client.post(
        f"{API}/site-tokens", headers=headers, json={"site_id": site_id, "name": "edge"}
    )


async def _bind(http_client, headers, device_id, site_id):
    return await http_client.patch(
        f"{API}/devices/{device_id}", headers=headers, json={"site_id": site_id}
    )


# Migration backfill plan ------------------------------------------------------










# Site creation and tokens -----------------------------------------------------


async def test_new_site_belongs_to_the_minting_org(http_client, tenant_a, owners):
    org_a, headers_a = owners["a"]
    minted = await _mint(http_client, headers_a, "site-new-a")
    assert minted.status_code == 201, minted.text
    view = await http_client.get(f"{API}/sites/site-new-a", headers=headers_a)
    assert view.status_code == 200, view.text
    assert view.json()["owner_org"] == str(org_a)


async def test_other_org_cannot_mint_or_revoke_and_owner_can(http_client, tenant_a, owners):
    _, headers_a = owners["a"]
    _, headers_b = owners["b"]
    minted = await _mint(http_client, headers_a, "site-a")
    assert minted.status_code == 201, minted.text
    token_id = minted.json()["id"]
    refused = await _mint(http_client, headers_b, "site-a")
    assert refused.status_code == 403, refused.text
    not_revoked = await http_client.delete(f"{API}/site-tokens/{token_id}", headers=headers_b)
    assert not_revoked.status_code == 403, not_revoked.text
    hidden = await http_client.get(f"{API}/sites/site-a", headers=headers_b)
    assert hidden.status_code == 403
    again = await _mint(http_client, headers_a, "site-a")
    assert again.status_code == 201, again.text
    revoked = await http_client.delete(f"{API}/site-tokens/{token_id}", headers=headers_a)
    assert revoked.status_code == 204, revoked.text


@pytest.mark.parametrize("caller", ["support", "service", "internal"])
async def test_host_support_acts_on_any_site(http_client, tenant_a, owners, caller):
    _, headers_a = owners["a"]
    headers = {
        "support": _support(tenant_a),
        "service": _service(tenant_a),
        "internal": internal_settle_headers(tenant_a),
    }[caller]
    assert (await _mint(http_client, headers_a, "site-a")).status_code == 201
    minted = await _mint(http_client, headers, "site-a")
    assert minted.status_code == 201, minted.text
    revoked = await http_client.delete(f"{API}/site-tokens/{minted.json()['id']}", headers=headers)
    assert revoked.status_code == 204, revoked.text


async def test_site_without_owner_mints_for_host_support_only(app, http_client, tenant_a, owners):
    _, headers_a = owners["a"]
    created = await _mint(http_client, _support(tenant_a), "site-unowned")
    assert created.status_code == 201, created.text
    assert _store(app).sites_for(tenant_a).get("site-unowned").owner_org is None
    refused = await _mint(http_client, headers_a, "site-unowned")
    assert refused.status_code == 403, refused.text
    not_revoked = await http_client.delete(
        f"{API}/site-tokens/{created.json()['id']}", headers=headers_a
    )
    assert not_revoked.status_code == 403


async def test_legacy_mixed_binding_is_not_guessed(app, http_client, tenant_a, owners, devices):
    _, headers_a = owners["a"]
    _bind_directly(app, tenant_a, devices["a"], "site-legacy")
    _bind_directly(app, tenant_a, devices["b"], "site-legacy")
    refused = await _mint(http_client, headers_a, "site-legacy")
    assert refused.status_code == 403, refused.text
    assert _store(app).sites_for(tenant_a).get("site-legacy").owner_org is None


# Binding ----------------------------------------------------------------------


async def test_binding_requires_the_device_org_to_own_the_site(http_client, tenant_a, owners, devices):
    _, headers_a = owners["a"]
    _, headers_b = owners["b"]
    bound = await _bind(http_client, headers_a, devices["a"], "site-a")
    assert bound.status_code == 200, bound.text
    refused = await _bind(http_client, headers_b, devices["b"], "site-a")
    assert refused.status_code == 403, refused.text
    for headers in (_support(tenant_a), _service(tenant_a), internal_settle_headers(tenant_a)):
        still_refused = await _bind(http_client, headers, devices["b"], "site-a")
        assert still_refused.status_code == 403, still_refused.text
        allowed = await _bind(http_client, headers, devices["a"], "site-a")
        assert allowed.status_code == 200, allowed.text
    own = await _bind(http_client, headers_b, devices["b"], "site-b")
    assert own.status_code == 200, own.text
    unbound = await _bind(http_client, headers_b, devices["b"], "")
    assert unbound.status_code == 200 and unbound.json()["site_id"] is None


async def test_binding_to_a_site_without_owner_is_refused(app, http_client, tenant_a, owners, devices):
    _, headers_a = owners["a"]
    _store(app).sites_for(tenant_a)["site-unowned"] = Site(
        tenant_id=tenant_a, site_id="site-unowned", owner_org=None, created_at=datetime.now(UTC)
    )
    refused = await _bind(http_client, headers_a, devices["a"], "site-unowned")
    assert refused.status_code == 409, refused.text


# Site-token routes ------------------------------------------------------------


async def test_site_token_acts_only_on_owner_org_devices(app, http_client, tenant_a, owners, devices):
    _, headers_a = owners["a"]
    assert (await _bind(http_client, headers_a, devices["a"], "site-a")).status_code == 200
    token = (await _mint(http_client, headers_a, "site-a")).json()["token"]
    seen = await http_client.get(f"{API}/site/devices/{devices['a']}", headers=_bearer(token))
    assert seen.status_code == 200, seen.text
    paused = await http_client.post(
        f"{API}/jobs", headers=headers_a,
        json={"device_id": str(devices["a"]), "kind": "sell_pause"},
    )
    assert paused.status_code == 201, paused.text
    # Another organization's device bound before owners were checked.
    _bind_directly(app, tenant_a, devices["b"], "site-a")
    hidden = await http_client.get(f"{API}/site/devices/{devices['b']}", headers=_bearer(token))
    assert hidden.status_code == 404, hidden.text
    refused = await http_client.post(
        f"{API}/site/jobs", headers=_bearer(token),
        json={"device_id": str(devices["b"]), "kind": "sell_pause"},
    )
    assert refused.status_code == 404, refused.text
    support_job = await http_client.post(
        f"{API}/jobs", headers=_support(tenant_a),
        json={"device_id": str(devices["b"]), "kind": "sell_pause"},
    )
    assert support_job.status_code == 201, support_job.text
    job = await http_client.get(f"{API}/site/jobs/{support_job.json()['id']}", headers=_bearer(token))
    assert job.status_code == 404, job.text
    own_job = await http_client.get(f"{API}/site/jobs/{paused.json()['id']}", headers=_bearer(token))
    assert own_job.status_code == 200, own_job.text


async def test_unowned_site_token_works_for_one_org_and_denies_ambiguity(
    app, http_client, tenant_a, owners, devices, caplog
):
    created = await _mint(http_client, _support(tenant_a), "site-unowned")
    token = created.json()["token"]
    _bind_directly(app, tenant_a, devices["a"], "site-unowned")
    seen = await http_client.get(f"{API}/site/devices/{devices['a']}", headers=_bearer(token))
    assert seen.status_code == 200, seen.text
    _bind_directly(app, tenant_a, devices["b"], "site-unowned")
    with caplog.at_level(logging.WARNING, logger="hypermesh_service.sites"):
        for name in ("a", "b"):
            denied = await http_client.get(
                f"{API}/site/devices/{devices[name]}", headers=_bearer(token)
            )
            assert denied.status_code == 404, denied.text
    assert "site-unowned" in caplog.text and "2 bound organizations" in caplog.text


# Owner assignment -------------------------------------------------------------


async def test_host_support_assigns_an_owner(app, http_client, tenant_a, owners, devices):
    org_a, headers_a = owners["a"]
    _, headers_b = owners["b"]
    token = (await _mint(http_client, _support(tenant_a), "site-unowned")).json()["token"]
    _bind_directly(app, tenant_a, devices["a"], "site-unowned")
    _bind_directly(app, tenant_a, devices["b"], "site-unowned")
    view = await http_client.get(f"{API}/sites/site-unowned", headers=_support(tenant_a))
    assert view.status_code == 200, view.text
    assert view.json()["owner_org"] is None
    assert len(view.json()["bound_device_orgs"]) == 2
    body = {"owner_org": str(org_a)}
    for headers in (headers_a, headers_b):
        refused = await http_client.put(f"{API}/sites/site-unowned/owner", headers=headers, json=body)
        assert refused.status_code == 403, refused.text
    assigned = await http_client.put(
        f"{API}/sites/site-unowned/owner", headers=_support(tenant_a), json=body
    )
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["owner_org"] == str(org_a)
    # Tokens minted before the owner was set are revoked.
    old = await http_client.get(f"{API}/site/devices/{devices['a']}", headers=_bearer(token))
    assert old.status_code == 401, old.text
    minted = await _mint(http_client, headers_a, "site-unowned")
    assert minted.status_code == 201
    fresh = minted.json()["token"]
    seen = await http_client.get(f"{API}/site/devices/{devices['a']}", headers=_bearer(fresh))
    assert seen.status_code == 200, seen.text
    hidden = await http_client.get(f"{API}/site/devices/{devices['b']}", headers=_bearer(fresh))
    assert hidden.status_code == 404
    assert (await _mint(http_client, headers_b, "site-unowned")).status_code == 403


async def test_reassigning_an_owner_revokes_the_previous_owners_tokens(
    http_client, tenant_a, owners, devices
):
    _, headers_a = owners["a"]
    org_b, headers_b = owners["b"]
    assert (await _bind(http_client, headers_a, devices["a"], "site-moving")).status_code == 200
    token = (await _mint(http_client, headers_a, "site-moving")).json()["token"]
    unchanged = await http_client.put(
        f"{API}/sites/site-moving/owner", headers=_support(tenant_a),
        json={"owner_org": str(owners["a"][0])},
    )
    assert unchanged.status_code == 200, unchanged.text
    # Every assignment revokes, so an overlapping assignment cannot leave an
    # intermediate owner's token alive.
    gone = await http_client.get(f"{API}/site/devices/{devices['a']}", headers=_bearer(token))
    assert gone.status_code == 401, gone.text
    token = (await _mint(http_client, headers_a, "site-moving")).json()["token"]
    still = await http_client.get(f"{API}/site/devices/{devices['a']}", headers=_bearer(token))
    assert still.status_code == 200, still.text
    moved = await http_client.put(
        f"{API}/sites/site-moving/owner", headers=_support(tenant_a),
        json={"owner_org": str(org_b)},
    )
    assert moved.status_code == 200, moved.text
    assert (await _bind(http_client, headers_b, devices["b"], "site-moving")).status_code == 200
    for device in ("a", "b"):
        stale = await http_client.get(
            f"{API}/site/devices/{devices[device]}", headers=_bearer(token)
        )
        assert stale.status_code == 401, stale.text
        refused = await http_client.post(
            f"{API}/site/jobs", headers=_bearer(token),
            json={"device_id": str(devices[device]), "kind": "sell_pause"},
        )
        assert refused.status_code == 401, refused.text


async def test_owner_must_be_a_host_organization_of_the_tenant(http_client, tenant_a, owners, devices):
    _, headers_a = owners["a"]
    assert (await _bind(http_client, headers_a, devices["a"], "site-typo")).status_code == 200
    unknown = await http_client.put(
        f"{API}/sites/site-typo/owner", headers=_support(tenant_a),
        json={"owner_org": str(uuid.uuid4())},
    )
    assert unknown.status_code == 422, unknown.text
    view = await http_client.get(f"{API}/sites/site-typo", headers=headers_a)
    assert view.json()["owner_org"] == str(owners["a"][0])


# Device creation and concurrent owner changes ---------------------------------


async def test_device_created_with_a_site_follows_the_binding_rules(
    app, http_client, tenant_a, owners
):
    org_a, headers_a = owners["a"]
    org_b, headers_b = owners["b"]
    first = await http_client.post(
        f"{API}/devices", headers=headers_a, json={**_device_body(org_a), "site_id": "site-made"}
    )
    assert first.status_code == 201, first.text
    view = await http_client.get(f"{API}/sites/site-made", headers=headers_a)
    assert view.json()["owner_org"] == str(org_a)
    same = await http_client.post(
        f"{API}/devices", headers=headers_a, json={**_device_body(org_a), "site_id": "site-made"}
    )
    assert same.status_code == 201, same.text
    count = len(_store(app).devices_for(tenant_a))
    other = await http_client.post(
        f"{API}/devices", headers=headers_b, json={**_device_body(org_b), "site_id": "site-made"}
    )
    assert other.status_code == 403, other.text
    _store(app).create_site_once(
        Site(tenant_id=tenant_a, site_id="site-ownerless", owner_org=None, created_at=datetime.now(UTC))
    )
    ownerless = await http_client.post(
        f"{API}/devices", headers=headers_b,
        json={**_device_body(org_b), "site_id": "site-ownerless"},
    )
    assert ownerless.status_code == 409, ownerless.text
    assert len(_store(app).devices_for(tenant_a)) == count


async def test_device_creation_is_undone_when_the_owner_changes_mid_request(
    app, http_client, tenant_a, owners, devices, monkeypatch
):
    from hypermesh_service.interfaces.api import routes

    org_a, headers_a = owners["a"]
    org_b, _ = owners["b"]
    assert (await _bind(http_client, headers_a, devices["a"], "site-race")).status_code == 200
    store = _store(app)
    checked = routes.require_bindable

    def check_then_reassign(site, device):
        checked(site, device)
        store.assign_site_owner(tenant_a, "site-race", org_b)

    monkeypatch.setattr(routes, "require_bindable", check_then_reassign)
    count = len(store.devices_for(tenant_a))
    created = await http_client.post(
        f"{API}/devices", headers=headers_a, json={**_device_body(org_a), "site_id": "site-race"}
    )
    assert created.status_code == 409, created.text
    assert len(store.devices_for(tenant_a)) == count
    assert len(store._persist.load_rows("devices", tenant_a)) == count


async def test_bind_stores_nothing_when_the_owner_changes_after_its_check(
    app, http_client, tenant_a, owners, devices, monkeypatch
):
    from hypermesh_service.interfaces.api import routes

    _, headers_a = owners["a"]
    org_b, _ = owners["b"]
    assert (await _bind(http_client, headers_a, devices["a"], "site-first")).status_code == 200
    assert (await _bind(http_client, headers_a, devices["a"], "site-bind-race")).status_code == 200
    assert (await _bind(http_client, headers_a, devices["a"], "site-first")).status_code == 200
    store = _store(app)
    checked = routes.require_bindable

    def check_then_reassign(site, device):
        checked(site, device)
        store.assign_site_owner(tenant_a, "site-bind-race", org_b)

    monkeypatch.setattr(routes, "require_bindable", check_then_reassign)
    failed = await _bind(http_client, headers_a, devices["a"], "site-bind-race")
    assert failed.status_code == 409, failed.text
    stored = store._persist.load_rows("devices", tenant_a)[str(devices["a"])]
    assert stored["site_id"] == "site-first"
    assert store.devices_for(tenant_a)[devices["a"]].site_id == "site-first"


async def test_unknown_site_is_404(http_client, tenant_a):
    missing = await http_client.get(f"{API}/sites/site-nowhere", headers=_support(tenant_a))
    assert missing.status_code == 404


async def test_owner_change_retires_tokens_a_replica_still_holds(
    app, http_client, tenant_a, owners, devices
):
    """Another replica can hold the old token unrevoked in its cache."""

    _, headers_a = owners["a"]
    org_b, headers_b = owners["b"]
    assert (await _bind(http_client, headers_a, devices["a"], "site-replica")).status_code == 200
    token = (await _mint(http_client, headers_a, "site-replica")).json()["token"]
    grants = "/api/v1/grants/v0/grants?status=proposed"
    assert (await http_client.get(grants, headers=_bearer(token))).status_code == 200
    tokens = _store(app).site_tokens[tenant_a]
    cached = {key: row for key, row in tokens.items() if row.site_id == "site-replica"}
    moved = await http_client.put(
        f"{API}/sites/site-replica/owner", headers=_support(tenant_a),
        json={"owner_org": str(org_b)},
    )
    assert moved.status_code == 200, moved.text
    assert (await _bind(http_client, headers_b, devices["b"], "site-replica")).status_code == 200
    # Put the unrevoked rows back in memory only, as a replica that missed the
    # revocation would still have them.
    tokens.update(cached)
    assert all(row.revoked_at is None for row in tokens.values() if row.site_id == "site-replica")
    for request in (
        http_client.get(f"{API}/site/devices/{devices['b']}", headers=_bearer(token)),
        http_client.post(
            f"{API}/site/jobs", headers=_bearer(token),
            json={"device_id": str(devices["b"]), "kind": "sell_pause"},
        ),
        http_client.get(grants, headers=_bearer(token)),
    ):
        stale = await request
        assert stale.status_code == 401, stale.text
    fresh = (await _mint(http_client, headers_b, "site-replica")).json()["token"]
    seen = await http_client.get(f"{API}/site/devices/{devices['b']}", headers=_bearer(fresh))
    assert seen.status_code == 200, seen.text


def _drop_cached_token(store, tenant_id, token_id):
    """Remove one token from this process only. Persist keeps the row."""

    store.site_tokens.get(tenant_id, {}).pop(uuid.UUID(str(token_id)), None)


def _persisted_token(store, tenant_id, token_id):
    bucket = store._persist.rows["site_tokens"][str(tenant_id)]
    for payload in bucket.values():
        if str(payload.get("id")) == str(token_id):
            return payload
    raise AssertionError(token_id)


async def test_token_minted_on_another_replica_verifies_when_live(
    app, http_client, tenant_a, owners, devices
):
    """A replica that never cached the mint still accepts a live token.

    Revoked, expired, and owner-changed tokens stay refused when they are
    also absent from this replica's list.
    """

    _, headers_a = owners["a"]
    org_b, headers_b = owners["b"]
    assert (await _bind(http_client, headers_a, devices["a"], "site-cross")).status_code == 200
    store = _store(app)

    async def absent(mint_headers, site_id="site-cross"):
        minted = await _mint(http_client, mint_headers, site_id)
        assert minted.status_code == 201, minted.text
        body = minted.json()
        _drop_cached_token(store, tenant_a, body["id"])
        assert uuid.UUID(body["id"]) not in store.site_tokens.get(tenant_a, {})
        return body

    live = await absent(headers_a)
    seen = await http_client.get(
        f"{API}/site/devices/{devices['a']}", headers=_bearer(live["token"])
    )
    assert seen.status_code == 200, seen.text
    assert uuid.UUID(live["id"]) in store.site_tokens[tenant_a]

    unknown = await http_client.get(
        f"{API}/site/devices/{devices['a']}", headers=_bearer("hm_site_" + "z" * 24)
    )
    assert unknown.status_code == 401, unknown.text

    revoked_mint = await _mint(http_client, headers_a, "site-cross")
    assert revoked_mint.status_code == 201, revoked_mint.text
    revoked = revoked_mint.json()
    assert (await http_client.delete(
        f"{API}/site-tokens/{revoked['id']}", headers=headers_a
    )).status_code == 204
    _drop_cached_token(store, tenant_a, revoked["id"])
    assert uuid.UUID(revoked["id"]) not in store.site_tokens.get(tenant_a, {})
    refused = await http_client.get(
        f"{API}/site/devices/{devices['a']}", headers=_bearer(revoked["token"])
    )
    assert refused.status_code == 401, refused.text

    expiring = await http_client.post(
        f"{API}/site-tokens", headers=headers_a,
        json={"site_id": "site-cross", "name": "edge", "expires_in_seconds": 60},
    )
    assert expiring.status_code == 201, expiring.text
    expired = expiring.json()
    _persisted_token(store, tenant_a, expired["id"])["expires_at"] = "2000-01-01T00:00:00+00:00"
    _drop_cached_token(store, tenant_a, expired["id"])
    assert uuid.UUID(expired["id"]) not in store.site_tokens.get(tenant_a, {})
    stale = await http_client.get(
        f"{API}/site/devices/{devices['a']}", headers=_bearer(expired["token"])
    )
    assert stale.status_code == 401, stale.text

    previous = await absent(headers_a)
    moved = await http_client.put(
        f"{API}/sites/site-cross/owner", headers=_support(tenant_a),
        json={"owner_org": str(org_b)},
    )
    assert moved.status_code == 200, moved.text
    _drop_cached_token(store, tenant_a, previous["id"])
    assert (await _bind(http_client, headers_b, devices["b"], "site-cross")).status_code == 200
    assert uuid.UUID(previous["id"]) not in store.site_tokens.get(tenant_a, {})
    changed = await http_client.get(
        f"{API}/site/devices/{devices['b']}", headers=_bearer(previous["token"])
    )
    assert changed.status_code == 401, changed.text
    replacement = await absent(headers_b)
    accepted = await http_client.get(
        f"{API}/site/devices/{devices['b']}", headers=_bearer(replacement["token"])
    )
    assert accepted.status_code == 200, accepted.text


async def test_site_token_checks_read_only_the_presented_row(
    app, http_client, tenant_a, owners, devices, monkeypatch
):
    """Verification and minting never reload every token in the tenant.

    A revocation written to persist by another replica is still seen.
    """

    _, headers_a = owners["a"]
    assert (await _bind(http_client, headers_a, devices["a"], "site-one-row")).status_code == 200
    for _ in range(3):
        assert (await _mint(http_client, headers_a, "site-one-row")).status_code == 201
    store = _store(app)
    persist = store._persist
    original = persist.load_rows
    tenant_scans = []

    def counting(table, tenant_id, **options):
        if table == "site_tokens":
            tenant_scans.append(tenant_id)
        return original(table, tenant_id, **options)

    monkeypatch.setattr(persist, "load_rows", counting)
    minted = await _mint(http_client, headers_a, "site-one-row")
    assert minted.status_code == 201, minted.text
    token = minted.json()
    seen = await http_client.get(
        f"{API}/site/devices/{devices['a']}", headers=_bearer(token["token"])
    )
    assert seen.status_code == 200, seen.text
    assert tenant_scans == []

    _persisted_token(store, tenant_a, token["id"])["revoked_at"] = "2026-01-01T00:00:00+00:00"
    refused = await http_client.get(
        f"{API}/site/devices/{devices['a']}", headers=_bearer(token["token"])
    )
    assert refused.status_code == 401, refused.text
    assert tenant_scans == []


async def test_token_revoked_during_a_request_is_refused(
    app, http_client, tenant_a, owners, devices, monkeypatch
):
    """An owner change can commit after a site-token request authenticated."""

    from hypermesh_service import sites
    from hypermesh_service.interfaces.api import auditor_routes, grant_routes

    _, headers_a = owners["a"]
    org_b, headers_b = owners["b"]
    assert (await _bind(http_client, headers_a, devices["a"], "site-inflight")).status_code == 200
    token = (await _mint(http_client, headers_a, "site-inflight")).json()["token"]
    store = _store(app)
    tickets_before = set(store.auditor_tickets_for(tenant_a).keys())
    grants_before = set(store.privilege_grants_for(tenant_a).keys())

    def reassign_during(original):
        def wrapped(*args, **kwargs):
            result = original(*args, **kwargs)
            store.assign_site_owner(tenant_a, "site-inflight", org_b)
            return result

        return wrapped

    # Device route: the owner read sees the new owner, so the token must fail.
    with monkeypatch.context() as patch:
        patch.setattr(sites, "stored_site", reassign_during(sites.stored_site))
        seen = await http_client.get(
            f"{API}/site/devices/{devices['a']}", headers=_bearer(token)
        )
    assert seen.status_code == 401, seen.text

    # Ticket and grant creation: the row written mid-request is removed.
    for module, name in ((auditor_routes, "new_open_ticket"), (grant_routes, "new_proposed_grant")):
        assert (await http_client.put(
            f"{API}/sites/site-inflight/owner", headers=_support(tenant_a),
            json={"owner_org": str(owners["a"][0])},
        )).status_code == 200
        token = (await _mint(http_client, headers_a, "site-inflight")).json()["token"]
        with monkeypatch.context() as patch:
            patch.setattr(module, name, reassign_during(getattr(module, name)))
            if module is auditor_routes:
                made = await http_client.post(
                    "/api/v1/auditor/v0/tickets", headers=_bearer(token),
                    json=_ticket_body("site-inflight"),
                )
            else:
                made = await http_client.post(
                    "/api/v1/grants/v0/grants", headers=_bearer(token),
                    json=_grant_body("site-inflight"),
                )
        assert made.status_code == 401, made.text
    assert set(store.auditor_tickets_for(tenant_a).keys()) == tickets_before
    assert set(store.privilege_grants_for(tenant_a).keys()) == grants_before


async def test_site_owner_read_errors_fail_closed(app, http_client, tenant_a, owners, devices):
    _, headers_a = owners["a"]
    assert (await _bind(http_client, headers_a, devices["a"], "site-strict")).status_code == 200
    store = _store(app)
    persist = store._persist
    original = persist.load_rows

    def failing(table, tenant_id, *, strict=False):
        if table == "sites":
            if strict:
                raise RuntimeError("hypermesh_sites unavailable")
            return {}
        return original(table, tenant_id, strict=strict)

    persist.load_rows = failing
    try:
        with pytest.raises(RuntimeError):
            store.reload_sites(tenant_a)
    finally:
        persist.load_rows = original
    store.reload_sites(tenant_a)
    assert store.sites_for(tenant_a)["site-strict"].owner_org == owners["a"][0]


async def test_mint_stores_nothing_when_the_owner_changes_after_its_check(
    app, http_client, tenant_a, owners, devices, monkeypatch
):
    from hypermesh_service.interfaces.api import routes

    _, headers_a = owners["a"]
    org_b, _ = owners["b"]
    assert (await _bind(http_client, headers_a, devices["a"], "site-mint-race")).status_code == 200
    store = _store(app)
    checked = routes.require_site_writer

    def check_then_reassign(site, writer):
        checked(site, writer)
        store.assign_site_owner(tenant_a, "site-mint-race", org_b)

    monkeypatch.setattr(routes, "require_site_writer", check_then_reassign)
    persisted = set(store._persist.load_rows("site_tokens", tenant_a))
    minted = await _mint(http_client, headers_a, "site-mint-race")
    assert minted.status_code == 409, minted.text
    assert "token" not in minted.json()
    assert set(store._persist.load_rows("site_tokens", tenant_a)) == persisted


async def test_support_mint_stores_nothing_when_the_owner_changes_after_its_check(
    app, http_client, tenant_a, owners, devices, monkeypatch
):
    from hypermesh_service.interfaces.api import routes

    _, headers_a = owners["a"]
    org_b, _ = owners["b"]
    assert (await _bind(http_client, headers_a, devices["a"], "site-support-race")).status_code == 200
    store = _store(app)
    checked = routes.require_site_writer

    def check_then_reassign(site, writer):
        checked(site, writer)
        store.assign_site_owner(tenant_a, "site-support-race", org_b)

    monkeypatch.setattr(routes, "require_site_writer", check_then_reassign)
    persisted = set(store._persist.load_rows("site_tokens", tenant_a))
    minted = await _mint(http_client, _support(tenant_a), "site-support-race")
    assert minted.status_code == 409, minted.text
    assert "token" not in minted.json()
    assert set(store._persist.load_rows("site_tokens", tenant_a)) == persisted


async def test_site_job_is_not_stored_when_the_token_is_revoked_mid_request(
    app, http_client, tenant_a, owners, devices, monkeypatch
):
    from hypermesh_service import site_jobs

    _, headers_a = owners["a"]
    org_b, _ = owners["b"]
    assert (await _bind(http_client, headers_a, devices["a"], "site-job-race")).status_code == 200
    token = (await _mint(http_client, headers_a, "site-job-race")).json()["token"]
    store = _store(app)
    original = site_jobs._insert_while_token_live

    def reassign_before_insert(store_arg, principal):
        insert = original(store_arg, principal)

        def wrapped(job):
            store.assign_site_owner(tenant_a, "site-job-race", org_b)
            insert(job)

        return wrapped

    monkeypatch.setattr(site_jobs, "_insert_while_token_live", reassign_before_insert)
    from datetime import UTC, datetime
    from hypermesh_service.domain.models import Lease, LeaseKind, LeaseStatus

    lease = Lease(
        id=uuid.uuid4(), tenant_id=tenant_a, device_id=devices["a"],
        renter_user_id=uuid.uuid4(), class_id="agx-large", reserved_hours=1,
        kind=LeaseKind.P1_HARDWARE, status=LeaseStatus.ACTIVE, created_at=datetime.now(UTC),
    )
    store.leases_for(tenant_a)[lease.id] = lease
    before = set(store._persist.load_rows("jobs", tenant_a))
    enqueued = await http_client.post(
        f"{API}/site/jobs", headers=_bearer(token),
        json={"device_id": str(devices["a"]), "kind": "lease_stop", "lease_id": str(lease.id)},
    )
    assert enqueued.status_code == 401, enqueued.text
    assert set(store._persist.load_rows("jobs", tenant_a)) == before
