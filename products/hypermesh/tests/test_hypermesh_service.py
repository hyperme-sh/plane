from __future__ import annotations
from hypermesh_service.seed import LLAMA_8B_HASH
from host_fixture import FYBER_AGX_DEVICE_ID

import uuid
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException

from hypermesh_service.domain.models import (
    CatalogEntry,
    HardwareClassId,
    Lease,
    LeaseCreate,
    LeaseKind,
    LeaseStatus,
    THIN_SUITE_ID,
    hash_enroll_token,
    resolve_path_b_suite_id,
)
from hypermesh_service.domain.money import (
    configured_take_bps,
    host_net_cents,
    platform_take_cents,
)
from hypermesh_service.events import (
    CERT_PATH_B_FAILED_V1,
    CERT_PATH_B_PASSED_V1,
    DEVICE_ENROLLED_V1,
    INSTANCE_CHECK_FAILED_V1,
)
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME
from hypermesh_service.tenant import browse_tenant_id, require_tenant_id
from conftest import as_operator
from conftest import (
    internal_settle_headers,
    agent_headers,
    enroll_seed_secret,
    tenant_session_headers,
    DEFAULT_RENTER_SUB,
)


class _Req:
    def __init__(self, headers: dict, tenant_id=None):
        self.headers = headers
        self.state = type("S", (), {"tenant_id": tenant_id})()


def test_require_tenant_id_rejects_missing_header():
    with pytest.raises(HTTPException) as exc:
        require_tenant_id(_Req({}))
    assert exc.value.status_code == 400


def test_require_tenant_id_rejects_header_only():
    with pytest.raises(HTTPException) as exc:
        require_tenant_id(_Req({"X-Tenant-ID": str(MARKETPLACE_TENANT_ID)}))
    assert exc.value.status_code == 401


def test_require_tenant_id_uses_session_claim():
    assert require_tenant_id(_Req(tenant_session_headers(MARKETPLACE_TENANT_ID))) == (
        MARKETPLACE_TENANT_ID
    )


def test_require_tenant_id_rejects_mismatched_header():
    headers = tenant_session_headers(MARKETPLACE_TENANT_ID)
    headers["X-Tenant-ID"] = "11111111-2222-3333-4444-555555555555"
    with pytest.raises(HTTPException) as exc:
        require_tenant_id(_Req(headers))
    assert exc.value.status_code == 403


def test_browse_tenant_id_defaults_to_marketplace():
    assert browse_tenant_id(_Req({})) == MARKETPLACE_TENANT_ID
    assert browse_tenant_id(_Req({"X-Tenant-ID": str(MARKETPLACE_TENANT_ID)})) == (
        MARKETPLACE_TENANT_ID
    )


def _unset_take_env(monkeypatch) -> None:
    monkeypatch.delenv("HYPERMESH_TAKE_BPS_P1", raising=False)
    monkeypatch.delenv("HYPERMESH_TAKE_BPS_P2", raising=False)


def test_p2_take_uses_explicit_eight_percent_fixture(monkeypatch):
    """An explicitly configured test rate controls the arithmetic."""

    gross = 10_000
    bps = configured_take_bps(LeaseKind.P2_LOADED_MODEL)
    take = platform_take_cents(gross, bps)
    net = host_net_cents(gross, bps)
    assert bps == 800
    assert take == 800
    assert net == 9200
    assert take + net == gross


def test_p1_take_uses_explicit_eight_percent_fixture(monkeypatch):
    gross = 10_000
    bps = configured_take_bps(LeaseKind.P1_HARDWARE)
    take = platform_take_cents(gross, bps)
    assert bps == 800
    assert take == 800


def test_non_default_take_bps_flows_through():
    gross = 10_000
    take = platform_take_cents(gross, 250)
    net = host_net_cents(gross, 250)
    assert take == (gross * 250) // 10_000
    assert net == gross - take
    assert take != platform_take_cents(gross, 800)


def test_one_dollar_lease_loses_no_card_fee():
    # A card fee (2.9% + 30c) would have taken 32 cents before the take.
    assert host_net_cents(100, 800) == 92
    assert platform_take_cents(100, 800) == 8


def test_take_bps_bounds_are_inclusive():
    gross = 10_000
    assert platform_take_cents(gross, 0) == 0
    assert host_net_cents(gross, 0) == gross
    assert platform_take_cents(gross, 10_000) == gross
    assert host_net_cents(gross, 10_000) == 0


@pytest.mark.parametrize("bps", [-1, 10_001, True, False, 800.0, "800"])
def test_take_bps_rejects_outside_0_to_10000(bps):
    with pytest.raises(ValueError, match="0 to 10000"):
        platform_take_cents(10_000, bps)
    with pytest.raises(ValueError, match="0 to 10000"):
        host_net_cents(10_000, bps)


@pytest.mark.parametrize("name", ["HYPERMESH_TAKE_BPS_P1", "HYPERMESH_TAKE_BPS_P2"])
@pytest.mark.parametrize("raw", [None, "", "  "])
def test_configured_take_bps_requires_both_rates(monkeypatch, name, raw):
    if raw is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, raw)
    with pytest.raises(ValueError, match=name + " must be explicitly configured"):
        configured_take_bps(LeaseKind.P1_HARDWARE)


def test_configured_non_default_take_bps_flows_through(monkeypatch):
    monkeypatch.setenv("HYPERMESH_TAKE_BPS_P1", "250")
    monkeypatch.setenv("HYPERMESH_TAKE_BPS_P2", "0")
    p1 = configured_take_bps(LeaseKind.P1_HARDWARE)
    p2 = configured_take_bps(LeaseKind.P2_LOADED_MODEL)
    gross = 10_000
    assert p1 == 250
    assert platform_take_cents(gross, p1) == platform_take_cents(gross, 250)
    assert p2 == 0
    assert host_net_cents(gross, p2) == gross


@pytest.mark.parametrize("raw", ["-1", "10001", "nope", "800.5"])
def test_configured_take_bps_rejects_bad_env(monkeypatch, raw):
    monkeypatch.setenv("HYPERMESH_TAKE_BPS_P2", raw)
    with pytest.raises(ValueError, match="0 to 10000"):
        configured_take_bps(LeaseKind.P2_LOADED_MODEL)


def test_lease_create_keeps_kinds_apart():
    renter = uuid.uuid4()
    p1 = LeaseCreate(request_id=uuid.uuid4(),
        kind=LeaseKind.P1_HARDWARE,
        renter_user_id=renter,
        class_id="agx-large",
    )
    assert p1.catalog_id is None
    assert p1.purpose is None
    assert p1.device_id is None
    with pytest.raises(ValueError):
        LeaseCreate(request_id=uuid.uuid4(),
            kind=LeaseKind.P2_LOADED_MODEL,
            renter_user_id=renter,
            class_id="agx-large",
        )


def test_product_events_do_not_include_ir_receipts_or_prompts():
    from hypermesh_service import events as hm_events

    names = [value for key, value in vars(hm_events).items() if key.endswith("_V1")]
    blob = " ".join(names).lower()
    assert "receipt" not in blob
    assert "prompt" not in blob
    assert "ir." not in blob
    assert "completion" not in blob


def test_enroll_token_hash_is_not_the_raw_value():
    raw = "enroll-token-fixture-value"
    digest = hash_enroll_token(raw)
    assert digest != raw
    assert len(digest) == 64


def test_path_b_suite_thin_v1_is_agx_only_not_stub():
    assert THIN_SUITE_ID == "thin-v1"
    assert resolve_path_b_suite_id(HardwareClassId.AGX_LARGE, None, None) == "thin-v1"
    assert resolve_path_b_suite_id(HardwareClassId.AGX_LARGE, None, "") == "thin-v1"
    assert resolve_path_b_suite_id(HardwareClassId.AGX_LARGE, None, "stub-suite-v1") == "thin-v1"
    assert resolve_path_b_suite_id(HardwareClassId.AGX_LARGE, "thin-v1", "thin-v1") == "thin-v1"
    assert resolve_path_b_suite_id(HardwareClassId.NX_VOLUME, "", "thin-v1") == ""
    assert resolve_path_b_suite_id(HardwareClassId.NX_VOLUME, "", "stub-suite-v1") == ""
    assert resolve_path_b_suite_id(HardwareClassId.NX_VOLUME, "", None) == ""


@pytest.mark.asyncio
async def test_health_and_openapi(http_client):
    health = await http_client.get("/api/v1/health/")
    assert health.status_code == 200
    assert health.json()["status"] == "Ok"
    spec = await http_client.get("/openapi.json")
    assert spec.status_code == 200
    paths = spec.json()["paths"]
    assert "/api/v1/hypermesh/leases" in paths
    assert "/api/v1/hypermesh/auditor-tickets" in paths
    lease_create = paths["/api/v1/hypermesh/leases"]["post"]
    lease_desc = (lease_create.get("description") or "").lower()
    assert "tenant-session" in lease_desc
    assert "purpose=service" in lease_desc
    assert "not raw keycloak" in lease_desc
    assert "kv-stashed" in lease_desc
    assert "/api/v1/hypermesh/renter/hosts" in paths
    assert "/api/v1/hypermesh/agent/enroll" in paths
    assert "/api/v1/hypermesh/agent/tunnel" in paths
    assert "/api/v1/hypermesh/devices/{device_id}/enroll-token" in paths
    assert "/api/v1/hypermesh/devices/{device_id}/deenroll" in paths
    assert "/api/v1/hypermesh/devices/{id}/path-b/runs" in paths
    assert "/api/v1/hypermesh/path-b/runs/{run_id}" in paths
    assert "/api/v1/hypermesh/host-certification/overrides" not in paths
    assert "/api/v1/hypermesh/classes/{class_id}/path-b/summary" not in paths
    assert "/api/v1/hypermesh/path-b/compare" not in paths
    assert "/api/v1/hypermesh/gateway/tickets" in paths
    assert "/api/v1/hypermesh/internal/gateways" in paths
    assert "/api/v1/hypermesh/site-tokens" in paths
    assert "/api/v1/hypermesh/site-tokens/me" in paths
    assert "/api/v1/hypermesh/internal/payment-succeeded" not in paths
    spec_body = spec.json()
    assert spec_body["info"]["title"] == "Spanopticon Hypermesh"
    renter_copy = spec_body["info"]["description"].lower()
    assert "path b" not in renter_copy
    assert "soak" not in renter_copy
    assert "jobkind" not in renter_copy
    assert "agent" not in renter_copy
    assert "payment.succeeded" not in renter_copy
    catalog_schema = spec_body["components"]["schemas"]["CatalogEntry"]
    assert "certified" in catalog_schema["properties"]
    assert "file_hash" in catalog_schema["properties"]
    assert "image_ref" in catalog_schema["properties"]
    job_create = spec_body["components"]["schemas"]["JobCreate"]
    assert job_create["properties"]["suite_id"]["default"] == THIN_SUITE_ID
    result_props = spec_body["components"]["schemas"]["JobResultBody"]["properties"]
    assert "image_hash" in result_props
    assert "digest" not in result_props
    heartbeat_props = spec_body["components"]["schemas"]["AgentHeartbeatRequest"]["properties"]
    assert "loaded_model_hash" in heartbeat_props
    agent_job_props = spec_body["components"]["schemas"]["AgentJob"]["properties"]
    assert "image_ref" in agent_job_props
    assert "image_digest" not in agent_job_props
    assert "suite_id" in agent_job_props
    catalog_desc = (catalog_schema.get("description") or "").lower()
    assert "soak" not in catalog_desc
    assert "path b" not in catalog_desc
    assert "agent" not in catalog_desc
    path_a_desc = (
        spec_body["components"]["schemas"].get("PathAAttest", {}).get("description") or ""
    ).lower()
    assert "agent" not in path_a_desc
    renter_paths = (
        "/api/v1/hypermesh/classes",
        "/api/v1/hypermesh/catalog",
        "/api/v1/hypermesh/leases",
        "/api/v1/hypermesh/renter/hosts",
        "/api/v1/hypermesh/renter/catalog",
        "/api/v1/hypermesh/renter/chat/completions",
    )
    renter_host = spec_body["components"]["schemas"]["RenterHost"]["properties"]
    assert set(renter_host) == {
        "qualified_protection_modes",
        "device_id",
        "public_label",
        "class_id",
        "certified",
        "online",
        "sell_state",
        "certified_catalog_ids",
    }
    assert "serial" not in renter_host
    assert "host_org_id" not in renter_host
    assert "certified_hosts" not in spec_body["components"]["schemas"]["CatalogEntry"]["properties"]
    renter_catalog = spec_body["components"]["schemas"]["RenterCatalogEntry"]["properties"]
    assert "certified_hosts" in renter_catalog
    assert "tokens_per_sec" not in renter_catalog
    assert "serial" not in renter_catalog
    host_ref = spec_body["components"]["schemas"]["CertifiedHostRef"]["properties"]
    assert set(host_ref) == {"device_id", "public_label"}
    assert spec_body["components"]["schemas"]["LeaseCreate"]["properties"]["device_id"]
    for path in renter_paths:
        for op in spec_body["paths"][path].values():
            if isinstance(op, dict):
                _renter_copy_must_stay_clean(
                    " ".join(
                        str(op.get(key) or "")
                        for key in ("summary", "description", "operationId")
                    )
                )
    assert spec_body["paths"]["/api/v1/hypermesh/catalog"]["get"].get("security") == []
    assert spec_body["paths"]["/api/v1/hypermesh/classes"]["get"].get("security") == []
    assert spec_body["paths"]["/api/v1/hypermesh/nodes"]["get"].get("security") == []
    assert "/api/v1/hypermesh/nodes" in paths
    catalog_desc = spec_body["paths"]["/api/v1/hypermesh/catalog"]["get"]["description"].lower()
    assert "public_sku" in catalog_desc
    assert "no key" in catalog_desc


@pytest.mark.asyncio
async def test_seed_inventory_is_marketplace_tenant_only(http_client, tenant_headers, tenant_b):
    classes = await http_client.get("/api/v1/hypermesh/classes", headers=tenant_headers)
    assert classes.status_code == 200
    ids = {row["id"] for row in classes.json()}
    assert ids == {"nx-volume", "agx-large"}
    assert "thor" not in ids
    assert all(row["public_sku"] is True for row in classes.json())
    by_id = {row["id"]: row for row in classes.json()}
    assert by_id["agx-large"]["path_b_suite_id"] == THIN_SUITE_ID
    assert by_id["nx-volume"]["path_b_suite_id"] != THIN_SUITE_ID

    catalog = await http_client.get("/api/v1/hypermesh/catalog", headers=tenant_headers)
    assert catalog.status_code == 200
    row = catalog.json()[0]
    assert row["id"] == CATALOG_LLAMA_8B
    assert row["certified"] is False
    assert row["tokens_per_sec"] is None
    assert row["file_hash"] == LLAMA_8B_HASH
    assert row["image_ref"] == SEEDED_LLAMA_RUNTIME
    for hw in classes.json():
        envelope = (hw.get("advertised_envelope") or "").lower()
        assert "soak" not in envelope
        assert "path b" not in envelope
        assert "agent" not in envelope

    other = await http_client.get(
        "/api/v1/hypermesh/classes",
        headers={"X-Tenant-ID": str(tenant_b)},
    )
    assert other.json() == []


@pytest.mark.asyncio
async def test_unauthenticated_catalog_and_classes_are_public(http_client, app):
    classes = await http_client.get("/api/v1/hypermesh/classes")
    assert classes.status_code == 200, classes.text
    ids = {row["id"] for row in classes.json()}
    assert ids == {"nx-volume", "agx-large"}
    assert "thor" not in ids
    assert all(row["public_sku"] is True for row in classes.json())
    assert all("tw" not in row["id"] for row in classes.json())

    store = app.state.hm_store
    store.catalog_for(MARKETPLACE_TENANT_ID)["thor-lab-weights"] = CatalogEntry(
        id="thor-lab-weights",
        tenant_id=MARKETPLACE_TENANT_ID,
        artifact_name="Thor lab weights",
        class_id="thor",
        certified=False,
        per_1k_token_cents=15,
        loaded_hour_min_cents=400,
    )
    catalog = await http_client.get("/api/v1/hypermesh/catalog")
    assert catalog.status_code == 200, catalog.text
    catalog_ids = {row["id"] for row in catalog.json()}
    assert CATALOG_LLAMA_8B in catalog_ids
    assert "thor-lab-weights" not in catalog_ids
    assert all(row["class_id"] != "thor" for row in catalog.json())


@pytest.mark.asyncio
async def test_unauthenticated_nodes_are_public(http_client, app):
    seed_label = f"agx-large {str(FYBER_AGX_DEVICE_ID)[:8]}"
    nodes = await http_client.get("/api/v1/hypermesh/nodes")
    assert nodes.status_code == 200, nodes.text
    assert seed_label not in {row["public_label"] for row in nodes.json()}

    store = app.state.hm_store
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID] = device.model_copy(
        update={"last_heartbeat_at": datetime.now(UTC)}
    )
    nodes = await http_client.get("/api/v1/hypermesh/nodes")
    assert nodes.status_code == 200, nodes.text
    rows = nodes.json()
    assert rows
    labels = {row["public_label"] for row in rows}
    assert seed_label in labels
    for row in rows:
        assert set(row) == {
            "public_label",
            "class_id",
            "certified",
            "online",
            "selling",
        }
        assert row["class_id"] in {"agx-large", "nx-volume"}
        assert "thor" not in row["public_label"]
        assert "serial" not in row
        assert "device_id" not in row
        assert "host_org_id" not in row
    seed = next(
        row
        for row in rows
        if row["public_label"] == f"agx-large {str(FYBER_AGX_DEVICE_ID)[:8]}"
    )
    assert seed["certified"] is True
    assert seed["online"] is True
    assert seed["selling"] is False


@pytest.mark.asyncio
async def test_lease_and_chat_still_need_credentials(http_client):
    renter = uuid.uuid4()
    checkout = await http_client.post(
        "/api/v1/hypermesh/leases",
        json={"request_id": str(uuid.uuid4()),
            "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B,
            "renter_user_id": DEFAULT_RENTER_SUB,
        },
    )
    hosts = await http_client.get("/api/v1/hypermesh/renter/hosts")
    leases = await http_client.get("/api/v1/hypermesh/leases")
    chat = await http_client.post(
        "/api/v1/hypermesh/renter/chat/completions",
        json={"lease_id": str(renter), "messages": []},
    )
    assert checkout.status_code == 400
    assert checkout.json()["detail"] == "X-Tenant-ID header is required"
    assert hosts.status_code == 400
    assert hosts.json()["detail"] == "X-Tenant-ID header is required"
    assert leases.status_code == 400
    assert leases.json()["detail"] == "X-Tenant-ID header is required"
    assert chat.status_code == 409
    assert chat.json()["detail"] == "instance not ready"


def _renter_copy_must_stay_clean(text: str) -> None:
    lowered = text.lower()
    assert "path b" not in lowered
    assert "soak" not in lowered
    assert "jobkind" not in lowered
    assert "agent" not in lowered
    assert "wired to a runtime" not in lowered


@pytest.mark.asyncio
async def test_p1_create_lease_409_when_no_box(http_client, tenant_headers):
    renter = uuid.uuid4()
    resp = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()),
            "kind": "p1_hardware",
            "class_id": "nx-volume",
            "renter_user_id": DEFAULT_RENTER_SUB,
        },
    )
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == "no box available"
    _renter_copy_must_stay_clean(resp.text)


@pytest.mark.asyncio
@pytest.mark.catalog_gate
async def test_p2_create_lease_409_when_nothing_certified(http_client, tenant_headers, app):
    store = app.state.hm_store
    store.catalog_for(MARKETPLACE_TENANT_ID)["nobody-runs-this"] = CatalogEntry(
        id="nobody-runs-this",
        tenant_id=MARKETPLACE_TENANT_ID,
        artifact_name="Unhosted weights",
        class_id="agx-large",
        certified=False,
        per_1k_token_cents=15,
        loaded_hour_min_cents=400,
    )
    renter = uuid.uuid4()
    resp = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()),
            "kind": "p2_loaded_model",
            "catalog_id": "nobody-runs-this",
            "renter_user_id": DEFAULT_RENTER_SUB,
        },
    )
    assert resp.status_code == 409, resp.text
    assert resp.json()["code"] == "catalog_uncertified"
    assert resp.json()["detail"] == "catalog row is not certified"
    _renter_copy_must_stay_clean(resp.text)


@pytest.mark.asyncio
async def test_agent_enroll_heartbeat_job_contract(
    http_client, tenant_headers, event_sink
):
    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=as_operator(tenant_headers),
        json={
            "class_id": "nx-volume",
            "host_org_id": str(uuid.uuid4()),
            "serial": "SEEED-NX-TEST-01",
            "lab": True,
            "path_a": {
                "sku": "Super J4012",
                "vendor": "Seeed",
                "module": "Orin NX 16GB",
                "intake_result": "accepted",
                "identity": "seeed-j4012-lab",
            },
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert "enroll_token_hash" not in body
    raw = body["issued_enroll_token"]
    assert raw
    device_id = body["id"]

    enrolled = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={"enroll_token": raw, "image_hash": "img-1"},
    )
    assert enrolled.status_code == 200, enrolled.text
    assert enrolled.json()["device_id"] == device_id
    secret = enrolled.json()["device_secret"]
    assert secret.startswith("hm_dev_")
    assert enrolled.json()["credential_prefix"] == secret.removeprefix("hm_dev_")[:8]
    assert DEVICE_ENROLLED_V1 in [e["event_type"] for e in event_sink]
    dumped = str(event_sink)
    assert raw not in dumped
    assert secret not in dumped

    no_secret = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=tenant_headers,
        json={"device_id": device_id, "image_hash": "img-1", "uptime_s": 12},
    )
    assert no_secret.status_code == 401

    headers = agent_headers(tenant_headers, secret)
    beat = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=headers,
        json={
            "device_id": device_id,
            "image_hash": "img-1",
            "uptime_s": 12,
            "thermal_c": 51.2,
            "loaded_model_hash": "lm-1",
        },
    )
    assert beat.status_code == 200

    init_cert = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": device_id},
    )
    assert init_cert.status_code == 200
    assert init_cert.json()["kind"] == "path_b"
    done = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{init_cert.json()['job_id']}/result",
        headers=headers,
        json={"passed": True, "image_hash": "img-1"},
    )
    assert done.status_code == 200, done.text

    job = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=as_operator(tenant_headers),
        json={"device_id": device_id, "kind": "path_b"},
    )
    assert job.status_code == 201
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": device_id},
    )
    assert pulled.status_code == 200
    assert pulled.json()["job_id"] == job.json()["id"]
    assert pulled.json()["kind"] == "path_b"
    assert pulled.json()["suite_id"] in {None, ""}
    assert "image_ref" in pulled.json()
    assert "image_hash" not in pulled.json()

    result = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{job.json()['id']}/result",
        headers=headers,
        json={"passed": True, "image_hash": "img-1"},
    )
    assert result.status_code == 200
    assert CERT_PATH_B_PASSED_V1 in [e["event_type"] for e in event_sink]


@pytest.mark.asyncio
async def test_failed_benchmark_reports_failure_and_keeps_unrelated_lease(
    http_client, tenant_headers, event_sink
):
    renter = uuid.uuid4()
    offered = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()),
            "kind": "p1_hardware",
            "class_id": "agx-large",
            "renter_user_id": DEFAULT_RENTER_SUB,
        },
    )
    assert offered.status_code == 201, offered.text
    lease = offered.json()
    paid = await http_client.post(
        "/api/v1/hypermesh/internal/payment-succeeded",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={
            "tenant_id": str(MARKETPLACE_TENANT_ID),
            "billing_record_id": lease["billing_record_id"],
            "amount_cents": 800,
            "currency": "usd",
            "user_id": str(renter),
        },
    )
    assert paid.json()["status"] == "starting"

    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    job = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "path_b"},
    )
    failed = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{job.json()['id']}/result",
        headers=headers,
        json={"passed": False},
    )
    assert failed.status_code == 200, failed.text
    assert failed.json()["status"] == "failed"
    types = [e["event_type"] for e in event_sink]
    assert CERT_PATH_B_FAILED_V1 in types
    current = await http_client.get(
        f"/api/v1/hypermesh/leases/{lease['id']}",
        headers=tenant_headers,
    )
    assert current.json()["status"] == "starting"


@pytest.mark.asyncio
async def test_instance_check_fail_drops_p2(http_client, tenant_headers, event_sink):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    job = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "instance_check"},
    )
    await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{job.json()['id']}/result",
        headers=agent_headers(tenant_headers, secret),
        json={"passed": False},
    )
    assert INSTANCE_CHECK_FAILED_V1 in [e["event_type"] for e in event_sink]
    devices = await http_client.get("/api/v1/hypermesh/devices", headers=tenant_headers)
    seed = next(d for d in devices.json() if d["id"] == str(FYBER_AGX_DEVICE_ID))
    assert seed["loaded_instance_state"] == "failed"
    assert seed["path_b_state"] == "green"


@pytest.mark.asyncio
async def test_devices_portal_view_is_host_status_without_secrets(
    http_client, tenant_headers
):
    full = await http_client.get("/api/v1/hypermesh/devices", headers=tenant_headers)
    assert full.status_code == 200
    portal = await http_client.get(
        "/api/v1/hypermesh/devices",
        headers=tenant_headers,
        params={"view": "portal"},
    )
    assert portal.status_code == 200
    row = next(d for d in portal.json() if d["id"] == str(FYBER_AGX_DEVICE_ID))
    assert row["path_b_state"] in {"green", "suspended", "uncertified"}
    assert "enroll_token_prefix" not in row
    assert "credential_prefix" not in row
    assert "usdc_pubkey" not in row
    assert "path_a" not in row
    assert "peer_private_key" not in row
    assert row["tunnel_status"] == "none"
    assert row["tunnel_peer_set"] is False
    assert row["tunnel_ack_applied"] is False


@pytest.mark.asyncio
async def test_portal_tunnel_posture_is_peer_and_ack_without_keys(
    http_client, app, tenant_headers
):
    """The host desk sees whether the latest tunnel is applied. Not the keys."""

    from hypermesh_service.domain.models import TunnelStatus
    from hypermesh_service.tunnels import allocate_tunnel

    listed = await http_client.get(
        "/api/v1/hypermesh/devices",
        headers=tenant_headers,
        params={"view": "portal"},
    )
    assert listed.status_code == 200
    store = app.state.hm_store
    lease_id = uuid.uuid4()
    tunnel = allocate_tunnel(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        lease_id=lease_id,
        device_id=FYBER_AGX_DEVICE_ID,
    )
    peer = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="

    waiting = await http_client.get(
        "/api/v1/hypermesh/devices",
        headers=tenant_headers,
        params={"view": "portal"},
    )
    row = next(d for d in waiting.json() if d["id"] == str(FYBER_AGX_DEVICE_ID))
    assert row["tunnel_status"] == "allocated"
    assert row["tunnel_peer_set"] is False
    assert row["tunnel_ack_applied"] is False
    dumped = waiting.text
    assert peer not in dumped
    assert tunnel.server_public_key not in dumped
    assert tunnel.client_address not in dumped
    assert "peer_private_key" not in row
    assert "server_private_key" not in row

    store.tunnels_for(MARKETPLACE_TENANT_ID)[tunnel.id] = tunnel.model_copy(
        update={"peer_public_key": peer, "ack_applied": True}
    )
    applied = await http_client.get(
        "/api/v1/hypermesh/devices",
        headers=tenant_headers,
        params={"view": "portal"},
    )
    row = next(d for d in applied.json() if d["id"] == str(FYBER_AGX_DEVICE_ID))
    assert row["tunnel_status"] == "allocated"
    assert row["tunnel_peer_set"] is True
    assert row["tunnel_ack_applied"] is True
    assert peer not in applied.text
    assert tunnel.server_public_key not in applied.text

    store.tunnels_for(MARKETPLACE_TENANT_ID)[tunnel.id] = tunnel.model_copy(
        update={
            "peer_public_key": peer,
            "ack_applied": True,
            "status": TunnelStatus.REVOKED,
        }
    )
    revoked = await http_client.get(
        "/api/v1/hypermesh/devices",
        headers=tenant_headers,
        params={"view": "portal"},
    )
    row = next(d for d in revoked.json() if d["id"] == str(FYBER_AGX_DEVICE_ID))
    assert row["tunnel_status"] == "revoked"
    assert row["tunnel_peer_set"] is False
    assert row["tunnel_ack_applied"] is False
    assert peer not in revoked.text


@pytest.mark.asyncio
async def test_get_device_exposes_enrolled_and_role_for_assignment(
    http_client, tenant_headers
):
    """AIuditor host assign reads these lock fields. Devices stay here."""

    res = await http_client.get(
        f"/api/v1/hypermesh/devices/{FYBER_AGX_DEVICE_ID}",
        headers=tenant_headers,
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["id"] == str(FYBER_AGX_DEVICE_ID)
    assert body["tenant_id"] == str(MARKETPLACE_TENANT_ID)
    assert body["enrolled"] is True
    assert body["role"] == "host"
    assert "device_secret_hash" not in body
    assert "enroll_token_hash" not in body


@pytest.mark.asyncio
async def test_enroll_returns_secret_once_and_agent_calls_401_without_it(
    http_client, tenant_headers
):
    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=as_operator(tenant_headers),
        json={
            "class_id": "nx-volume",
            "host_org_id": str(uuid.uuid4()),
            "serial": "SEEED-NX-SECRET-01",
            "path_a": {
                "sku": "Super J4012",
                "vendor": "Seeed",
                "module": "Orin NX 16GB",
                "intake_result": "accepted",
                "identity": "seeed-j4012-secret",
            },
        },
    )
    raw = created.json()["issued_enroll_token"]
    device_id = created.json()["id"]
    enrolled = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={"enroll_token": raw},
    )
    assert enrolled.status_code == 200
    secret = enrolled.json()["device_secret"]
    assert secret.startswith("hm_dev_")
    listed = await http_client.get("/api/v1/hypermesh/devices", headers=tenant_headers)
    assert secret not in listed.text
    assert "device_secret" not in listed.text

    reuse = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={"enroll_token": raw},
    )
    assert reuse.status_code == 409

    denied = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=tenant_headers,
        params={"device_id": device_id},
    )
    assert denied.status_code == 401
    wrong = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=agent_headers(tenant_headers, "hm_dev_not-a-real-secret"),
        params={"device_id": device_id},
    )
    assert wrong.status_code == 401
    mismatch = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=agent_headers(tenant_headers, secret),
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert mismatch.status_code == 403


@pytest.mark.asyncio
async def test_enroll_token_on_seed_device(http_client, tenant_headers):
    issued = await http_client.post(
        f"/api/v1/hypermesh/devices/{FYBER_AGX_DEVICE_ID}/enroll-token",
        headers=tenant_headers,
    )
    assert issued.status_code == 200, issued.text
    token = issued.json()["enroll_token"]
    assert token
    enrolled = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={"enroll_token": token},
    )
    assert enrolled.status_code == 200, enrolled.text
    assert enrolled.json()["device_id"] == str(FYBER_AGX_DEVICE_ID)
    secret = enrolled.json()["device_secret"]
    assert secret.startswith("hm_dev_")
    headers = agent_headers(tenant_headers, secret)
    beat = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=headers,
        json={
            "device_id": str(FYBER_AGX_DEVICE_ID),
            "uptime_s": 9,
            "loaded_model_hash": "lm-seed-agx",
        },
    )
    assert beat.status_code == 200
    listed = await http_client.get("/api/v1/hypermesh/devices", headers=tenant_headers)
    seed = next(d for d in listed.json() if d["id"] == str(FYBER_AGX_DEVICE_ID))
    assert seed["last_loaded_model_hash"] == "lm-seed-agx"

    init_cert = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert init_cert.status_code == 200
    assert init_cert.json()["kind"] == "path_b"
    assert init_cert.json()["suite_id"] == THIN_SUITE_ID
    done = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{init_cert.json()['job_id']}/result",
        headers=headers,
        json={"passed": True, "image_hash": "sha256:init-cert"},
    )
    assert done.status_code == 200, done.text
    job = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "path_b"},
    )
    assert job.status_code == 201, job.text
    assert job.json()["suite_id"] == THIN_SUITE_ID
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert pulled.status_code == 200, pulled.text
    assert pulled.json()["kind"] == "path_b"
    assert pulled.json()["suite_id"] == THIN_SUITE_ID
    assert pulled.json()["job_id"] == job.json()["id"]


@pytest.mark.asyncio
async def test_failed_benchmark_preserves_unrelated_lease_tunnel(http_client, tenant_headers):
    renter = uuid.uuid4()
    offered = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()),
            "kind": "p1_hardware",
            "class_id": "agx-large",
            "renter_user_id": DEFAULT_RENTER_SUB,
        },
    )
    lease = offered.json()
    paid = await http_client.post(
        "/api/v1/hypermesh/internal/payment-succeeded",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={
            "tenant_id": str(MARKETPLACE_TENANT_ID),
            "billing_record_id": lease["billing_record_id"],
            "amount_cents": 800,
            "currency": "usd",
            "user_id": str(renter),
        },
    )
    assert paid.json()["status"] == "starting"
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    tunnel = await http_client.get("/api/v1/hypermesh/agent/tunnel", headers=headers)
    assert tunnel.status_code == 409
    assert tunnel.json()["code"] == "peer_public_key_not_registered"
    assert "/api/v1/hypermesh/agent/tunnel/peer" in tunnel.json()["detail"]
    from hypermesh_service.tunnels import generate_wg_keypair

    _, host_pub = generate_wg_keypair()
    posted = await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/peer",
        headers=headers,
        json={"peer_public_key": host_pub},
    )
    assert posted.status_code == 200, posted.text
    assert posted.json()["peer_public_key"] == host_pub
    assert "peer_private_key" not in posted.json()
    again = await http_client.get("/api/v1/hypermesh/agent/tunnel", headers=headers)
    assert again.json()["peer_public_key"] == host_pub
    assert "peer_private_key" not in again.json()

    job = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "path_b"},
    )
    failed = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{job.json()['id']}/result",
        headers=headers,
        json={"passed": False},
    )
    assert failed.status_code == 200
    tunnel = await http_client.get("/api/v1/hypermesh/agent/tunnel", headers=headers)
    assert tunnel.status_code == 200, tunnel.text
    after = tunnel.json()
    assert after["status"] == "allocated"
    assert after["tunnel_id"] == again.json()["tunnel_id"]
    assert after["peer_public_key"] == host_pub
    assert "peer_private_key" not in after
