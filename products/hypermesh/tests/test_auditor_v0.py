from __future__ import annotations

import uuid

import pytest
from hypermesh_service.auditor import (
    AuditorResolve,
    AuditorTicketCreate,
    AuditorTicketPublic,
    apply_resolve,
    ui_actuation_state,
    upsert_key,
)
from hypermesh_service.operator_auth import PLANE_OPERATOR_REQUIRED
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.seed import (MARKETPLACE_TENANT_ID)
from hypermesh_service.site_auth import INVALID_SITE_TOKEN, SITE_TOKEN_REQUIRED
from hypermesh_service.store import HypermeshStore, new_seeded_store
from conftest import enroll_seed_secret, tenant_session_headers


@pytest.fixture
def tenant_headers(tenant_a):
    return tenant_session_headers(
        tenant_a,
        permissions=["operator:console", "operator:resolve"],
    )

SITE_ID = "net-tn-cottage"
TRACE_A = "550e8400-e29b-41d4-a716-446655440020"
RECEIPT_HELD = "550e8400-e29b-41d4-a716-446655440030"
HELD_CALL = "550e8400-e29b-41d4-a716-446655440021"
ACK_RECEIPT = "550e8400-e29b-41d4-a716-446655440050"
OTHER_RECEIPT = "550e8400-e29b-41d4-a716-446655440031"


def _create_body(**overrides) -> dict:
    body = {
        "schema": "fyber.auditor.ticket/v0",
        "site_id": SITE_ID,
        "trace_id": TRACE_A,
        "receipt_id": RECEIPT_HELD,
        "held_call_id": HELD_CALL,
        "reason_code": "rate_limit_hold",
        "severity": "high",
        "text_redacted": "hold_human site=net-tn-cottage receipt_id=… ip=203.0.113.50",
        "display": {
            "tool": "firewall.block_ip",
            "subject": {"kind": "ip", "value": "203.0.113.50"},
            "ttl_s": 86400,
        },
    }
    body.update(overrides)
    return body


async def _mint_site(http_client, tenant_headers, site_id: str = SITE_ID) -> str:
    minted = await http_client.post(
        "/api/v1/hypermesh/site-tokens",
        headers=tenant_headers,
        json={"site_id": site_id, "name": "cottage edge"},
    )
    assert minted.status_code == 201, minted.text
    return minted.json()["token"]


def _site_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_openapi_four_verbs_no_route_or_collection(http_client):
    spec = await http_client.get("/openapi.json")
    assert spec.status_code == 200
    paths = spec.json()["paths"]
    assert "/api/v1/auditor/v0/tickets" in paths
    assert paths["/api/v1/auditor/v0/tickets"].keys() == {"post"}
    assert "/api/v1/auditor/v0/tickets/{ticket_id}" in paths
    assert "get" in paths["/api/v1/auditor/v0/tickets/{ticket_id}"]
    assert "/api/v1/auditor/v0/tickets/{ticket_id}/resolve" in paths
    assert "/api/v1/auditor/v0/tickets/{ticket_id}/ack" in paths
    assert "/api/v1/auditor/v0/route" not in paths
    schemes = spec.json()["components"]["securitySchemes"]
    assert "SiteMachineToken" in schemes
    assert "Hypermesh" in spec.json()["info"]["description"]


@pytest.mark.asyncio
async def test_idempotent_create(http_client, tenant_headers):
    token = await _mint_site(http_client, tenant_headers)
    headers = _site_headers(token)

    first = await http_client.post("/api/v1/auditor/v0/tickets", headers=headers, json=_create_body())
    assert first.status_code == 200, first.text
    ticket_id = first.json()["ticket_id"]
    assert first.json()["schema"] == "fyber.auditor.ticket/v0"
    assert first.json()["status"] == "open"
    assert first.json()["site_acked_receipt_id"] is None
    assert first.json()["resolution"] is None

    replay = await http_client.post("/api/v1/auditor/v0/tickets", headers=headers, json=_create_body())
    assert replay.status_code == 200, replay.text
    assert replay.json()["ticket_id"] == ticket_id

    other = await http_client.post(
        "/api/v1/auditor/v0/tickets",
        headers=headers,
        json=_create_body(receipt_id=OTHER_RECEIPT),
    )
    assert other.status_code == 200, other.text
    assert other.json()["ticket_id"] != ticket_id

    null_key = _create_body(receipt_id=None, reason_code="propose_needs_ack")
    a = await http_client.post("/api/v1/auditor/v0/tickets", headers=headers, json=null_key)
    b = await http_client.post("/api/v1/auditor/v0/tickets", headers=headers, json=null_key)
    assert a.json()["ticket_id"] == b.json()["ticket_id"]
    different_reason = await http_client.post(
        "/api/v1/auditor/v0/tickets",
        headers=headers,
        json=_create_body(receipt_id=None, reason_code="post_action_audit"),
    )
    assert different_reason.json()["ticket_id"] != a.json()["ticket_id"]

    assert upsert_key(SITE_ID, uuid.UUID(RECEIPT_HELD), uuid.UUID(TRACE_A), "rate_limit_hold")[0] == "receipt"
    assert upsert_key(SITE_ID, None, uuid.UUID(TRACE_A), "rate_limit_hold")[0] == "trace"


@pytest.mark.asyncio
async def test_create_resolve_ack(http_client, tenant_headers):
    token = await _mint_site(http_client, tenant_headers)
    created = await http_client.post(
        "/api/v1/auditor/v0/tickets",
        headers=_site_headers(token),
        json=_create_body(),
    )
    assert created.status_code == 200, created.text
    ticket_id = created.json()["ticket_id"]
    assert created.json()["status"] == "open"

    open_ticket = AuditorTicketPublic.model_validate(created.json())
    assert ui_actuation_state(open_ticket) == "not_blocked"

    resolved = await http_client.post(
        f"/api/v1/auditor/v0/tickets/{ticket_id}/resolve",
        headers=tenant_headers,
        json={
            "resolution": "approved",
            "resolved_by": "spanopticon:user:chris",
            "notes_redacted": "ack ssh_brute hold; apply 24h block",
        },
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["status"] == "resolved"
    assert resolved.json()["resolution"] == "approved"
    assert resolved.json()["site_acked_receipt_id"] is None
    resolved_model = AuditorTicketPublic.model_validate(resolved.json())
    assert ui_actuation_state(resolved_model) == "pending_intent"
    assert ui_actuation_state(resolved_model) != "acked"

    replay = await http_client.post(
        f"/api/v1/auditor/v0/tickets/{ticket_id}/resolve",
        headers=tenant_headers,
        json={
            "resolution": "approved",
            "resolved_by": "spanopticon:user:chris",
            "notes_redacted": "ack ssh_brute hold; apply 24h block",
        },
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["ticket_id"] == ticket_id
    assert replay.json()["status"] == "resolved"

    conflict = await http_client.post(
        f"/api/v1/auditor/v0/tickets/{ticket_id}/resolve",
        headers=tenant_headers,
        json={"resolution": "denied", "resolved_by": "spanopticon:user:chris"},
    )
    assert conflict.status_code == 409

    ack_open = await http_client.post(
        f"/api/v1/auditor/v0/tickets/{uuid.uuid4()}/ack",
        headers=_site_headers(token),
        json={"receipt_id": ACK_RECEIPT},
    )
    assert ack_open.status_code == 404

    acked = await http_client.post(
        f"/api/v1/auditor/v0/tickets/{ticket_id}/ack",
        headers=_site_headers(token),
        json={"receipt_id": ACK_RECEIPT},
    )
    assert acked.status_code == 200, acked.text
    assert acked.json()["status"] == "acked"
    assert acked.json()["site_acked_receipt_id"] == ACK_RECEIPT
    acked_model = AuditorTicketPublic.model_validate(acked.json())
    assert ui_actuation_state(acked_model) == "acked"

    ack_replay = await http_client.post(
        f"/api/v1/auditor/v0/tickets/{ticket_id}/ack",
        headers=_site_headers(token),
        json={"receipt_id": ACK_RECEIPT},
    )
    assert ack_replay.status_code == 200
    assert ack_replay.json()["ticket_id"] == ticket_id

    ack_conflict = await http_client.post(
        f"/api/v1/auditor/v0/tickets/{ticket_id}/ack",
        headers=_site_headers(token),
        json={"receipt_id": str(uuid.uuid4())},
    )
    assert ack_conflict.status_code == 409

    got = await http_client.get(
        f"/api/v1/auditor/v0/tickets/{ticket_id}",
        headers=_site_headers(token),
    )
    assert got.status_code == 200
    assert got.json()["receipt_id"] == RECEIPT_HELD
    assert got.json()["site_acked_receipt_id"] == ACK_RECEIPT


@pytest.mark.asyncio
async def test_unknown_token_rejected(http_client, tenant_headers):
    token = await _mint_site(http_client, tenant_headers)
    created = await http_client.post(
        "/api/v1/auditor/v0/tickets",
        headers=_site_headers(token),
        json=_create_body(),
    )
    ticket_id = created.json()["ticket_id"]

    garbage = [
        {},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer not-a-token"},
        {"Authorization": "Bearer hm_site_"},
        {"Authorization": "Bearer hm_site_nope"},
        {"Authorization": "Bearer hm_gw_test"},
        {"Authorization": "Bearer hm_dev_box-secret"},
        {"Authorization": "Bearer hm1.payload.sig"},
    ]
    before = await http_client.get(
        f"/api/v1/auditor/v0/tickets/{ticket_id}",
        headers=_site_headers(token),
    )
    assert before.status_code == 200

    for headers in garbage:
        refused = await http_client.post(
            "/api/v1/auditor/v0/tickets",
            headers=headers,
            json=_create_body(receipt_id=str(uuid.uuid4())),
        )
        assert refused.status_code == 401, (headers, refused.text)
        assert refused.json()["detail"] in {SITE_TOKEN_REQUIRED, INVALID_SITE_TOKEN}
        leaked = await http_client.get(
            f"/api/v1/auditor/v0/tickets/{ticket_id}",
            headers=headers,
        )
        assert leaked.status_code in {400, 401}, leaked.text


@pytest.mark.asyncio
async def test_amended_bad_patch_rejected_ticket_stays_open(http_client, tenant_headers):
    token = await _mint_site(http_client, tenant_headers)
    created = await http_client.post(
        "/api/v1/auditor/v0/tickets",
        headers=_site_headers(token),
        json=_create_body(),
    )
    ticket_id = created.json()["ticket_id"]

    bad_patches = [
        {"resolution": "amended", "resolved_by": "spanopticon:user:chris", "patch": {"ttl_s": 3600, "alias": "x"}},
        {"resolution": "amended", "resolved_by": "spanopticon:user:chris", "patch": {"ttl_s": 3600, "ip": "203.0.113.50"}},
        {"resolution": "approved", "resolved_by": "spanopticon:user:chris", "patch": {"ttl_s": 3600}},
        {"resolution": "amended", "resolved_by": "spanopticon:user:chris", "patch": {}},
        {"resolution": "amended", "resolved_by": "spanopticon:user:chris"},
    ]
    for body in bad_patches:
        refused = await http_client.post(
            f"/api/v1/auditor/v0/tickets/{ticket_id}/resolve",
            headers=tenant_headers,
            json=body,
        )
        assert refused.status_code == 422, (body, refused.text)
        still = await http_client.get(
            f"/api/v1/auditor/v0/tickets/{ticket_id}",
            headers=_site_headers(token),
        )
        assert still.json()["status"] == "open"
        assert still.json()["resolution"] is None

    unblock = await http_client.post(
        "/api/v1/auditor/v0/tickets",
        headers=_site_headers(token),
        json=_create_body(
            receipt_id=str(uuid.uuid4()),
            display={"tool": "firewall.unblock_ip", "subject": {"kind": "ip", "value": "203.0.113.50"}},
        ),
    )
    unblock_id = unblock.json()["ticket_id"]
    no_allowlist = await http_client.post(
        f"/api/v1/auditor/v0/tickets/{unblock_id}/resolve",
        headers=tenant_headers,
        json={
            "resolution": "amended",
            "resolved_by": "spanopticon:user:chris",
            "patch": {"ttl_s": 3600},
        },
    )
    assert no_allowlist.status_code == 422
    still_open = await http_client.get(
        f"/api/v1/auditor/v0/tickets/{unblock_id}",
        headers=_site_headers(token),
    )
    assert still_open.json()["status"] == "open"

    ok = await http_client.post(
        f"/api/v1/auditor/v0/tickets/{ticket_id}/resolve",
        headers=tenant_headers,
        json={
            "resolution": "amended",
            "resolved_by": "spanopticon:user:chris",
            "patch": {"ttl_s": 3600},
            "notes_redacted": "shorten ttl_s to 1h",
        },
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "resolved"
    assert ok.json()["patch"] == {"ttl_s": 3600}


@pytest.mark.asyncio
async def test_no_route_and_no_collection(http_client, tenant_headers):
    token = await _mint_site(http_client, tenant_headers)
    routed = await http_client.post(
        "/api/v1/auditor/v0/route",
        headers=_site_headers(token),
        json=_create_body(),
    )
    assert routed.status_code == 404
    collection = await http_client.get("/api/v1/auditor/v0/tickets", headers=tenant_headers)
    assert collection.status_code in {404, 405}


@pytest.mark.asyncio
async def test_cross_site_is_404_and_body_site_must_match(http_client, tenant_headers):
    cottage = await _mint_site(http_client, tenant_headers, SITE_ID)
    other = await _mint_site(http_client, tenant_headers, "net-tn-other")
    created = await http_client.post(
        "/api/v1/auditor/v0/tickets",
        headers=_site_headers(cottage),
        json=_create_body(),
    )
    ticket_id = created.json()["ticket_id"]

    mismatch = await http_client.post(
        "/api/v1/auditor/v0/tickets",
        headers=_site_headers(cottage),
        json=_create_body(site_id="net-tn-other", receipt_id=str(uuid.uuid4())),
    )
    assert mismatch.status_code == 401

    crossed = await http_client.get(
        f"/api/v1/auditor/v0/tickets/{ticket_id}",
        headers=_site_headers(other),
    )
    assert crossed.status_code == 404

    crossed_ack = await http_client.post(
        f"/api/v1/auditor/v0/tickets/{ticket_id}/ack",
        headers=_site_headers(other),
        json={"receipt_id": ACK_RECEIPT},
    )
    assert crossed_ack.status_code == 404

    site_resolve = await http_client.post(
        f"/api/v1/auditor/v0/tickets/{ticket_id}/resolve",
        headers=_site_headers(cottage),
        json={"resolution": "approved", "resolved_by": "spanopticon:user:chris"},
    )
    assert site_resolve.status_code == 401
    assert site_resolve.json()["detail"] == PLANE_OPERATOR_REQUIRED


@pytest.mark.asyncio
async def test_ack_while_open_rejected(http_client, tenant_headers):
    token = await _mint_site(http_client, tenant_headers)
    created = await http_client.post(
        "/api/v1/auditor/v0/tickets",
        headers=_site_headers(token),
        json=_create_body(),
    )
    refused = await http_client.post(
        f"/api/v1/auditor/v0/tickets/{created.json()['ticket_id']}/ack",
        headers=_site_headers(token),
        json={"receipt_id": ACK_RECEIPT},
    )
    assert refused.status_code == 409
    assert created.json()["status"] == "open"


@pytest.mark.asyncio
async def test_timed_out_waiting_is_not_blocked(http_client, tenant_headers):
    token = await _mint_site(http_client, tenant_headers)
    created = await http_client.post(
        "/api/v1/auditor/v0/tickets",
        headers=_site_headers(token),
        json=_create_body(),
    )
    ticket_id = created.json()["ticket_id"]
    resolved = await http_client.post(
        f"/api/v1/auditor/v0/tickets/{ticket_id}/resolve",
        headers=tenant_headers,
        json={"resolution": "timed_out", "resolved_by": "spanopticon:worker:timeout"},
    )
    model = AuditorTicketPublic.model_validate(resolved.json())
    assert ui_actuation_state(model) == "timed_out_waiting"
    assert model.site_acked_receipt_id is None


@pytest.mark.asyncio
async def test_extra_create_keys_rejected(http_client, tenant_headers):
    token = await _mint_site(http_client, tenant_headers)
    body = _create_body()
    body["callback"] = "https://example.invalid/hook"
    refused = await http_client.post(
        "/api/v1/auditor/v0/tickets",
        headers=_site_headers(token),
        json=body,
    )
    assert refused.status_code == 422


@pytest.mark.asyncio
async def test_host_secret_is_not_a_site_token(http_client, tenant_headers):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    refused = await http_client.post(
        "/api/v1/auditor/v0/tickets",
        headers={"Authorization": f"Bearer {secret}"},
        json=_create_body(),
    )
    assert refused.status_code == 401


def test_persist_survives_auditor_ticket():
    session = MemoryPersistSession()
    first = new_seeded_store(session)
    body = AuditorTicketCreate.model_validate(_create_body())
    from hypermesh_service.auditor import new_open_ticket

    ticket = new_open_ticket(tenant_id=MARKETPLACE_TENANT_ID, body=body)
    first.auditor_tickets_for(MARKETPLACE_TENANT_ID)[ticket.ticket_id] = ticket
    second = HypermeshStore(session)
    restored = second.auditor_tickets_for(MARKETPLACE_TENANT_ID)[ticket.ticket_id]
    assert restored.site_id == SITE_ID
    assert restored.text_redacted == body.text_redacted
    assert restored.display.tool == "firewall.block_ip"
    assert restored.status == "open"
    key = upsert_key(SITE_ID, uuid.UUID(RECEIPT_HELD), uuid.UUID(TRACE_A), "rate_limit_hold")
    assert second.auditor_ticket_by_upsert_key(MARKETPLACE_TENANT_ID, key).ticket_id == ticket.ticket_id


def test_apply_resolve_rejects_bad_patch_without_mutating():
    body = AuditorTicketCreate.model_validate(_create_body())
    from hypermesh_service.auditor import new_open_ticket

    ticket = new_open_ticket(tenant_id=MARKETPLACE_TENANT_ID, body=body)
    with pytest.raises(ValueError):
        apply_resolve(
            ticket,
            AuditorResolve(
                resolution="amended",
                resolved_by="spanopticon:user:chris",
                patch={"ttl_s": 3600, "alias": "x"},
            ),
        )
    assert ticket.status == "open"
