from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID
"""Synthetic gateway-ticket + P2 instance-ready gate (plane).

Extends the first-dollar loop: after lease active, issue hm_gw_ and
GET /gateway/tickets. Plane chat stays 409 — the Fyber gateway is the hot path.
"""


from typing import Any
import uuid

import pytest

from conftest import DEFAULT_RENTER_SUB
from hypermesh_service.domain.models import CatalogEntry, P2_NOTHING_CERTIFIED

from hypermesh_service.instance_ready import p2_instance_ready, p2_instance_ready_from_views
from hypermesh_service.seed import (FYBER_TEST_GATEWAY_ID, MARKETPLACE_TENANT_ID)
from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME
from synthetic_host import (
    HOST_OS_TELEM,
    MODEL_DIGEST,
    SyntheticHostClient,
    assert_chat_instance_not_ready,
    assert_prompt_not_on_sink,
    catalog_llama_row,
    complete_lease,
    enqueue_path_b,
    get_lease,
    issue_gateway_secret,
    list_gateway_tickets,
    offer_and_pay_p2,
    run_first_dollar_to_active,
)


pytestmark = [pytest.mark.synthetic]


def test_p2_instance_ready_gate_matrix():
    assert p2_instance_ready(
        lease_status="active",
        tunnel_ack_applied=True,
        tunnel_status="allocated",
        catalog_certified=True,
        catalog_file_hash=MODEL_DIGEST,
    )
    negatives = (
        {"lease_status": "starting"},
        {"lease_status": "ended"},
        {"tunnel_ack_applied": False},
        {"tunnel_status": "revoked"},
        {"catalog_certified": False},
        {"catalog_file_hash": None},
        {"catalog_file_hash": ""},
        {"catalog_file_hash": "   "},
    )
    ready = dict(
        lease_status="active",
        tunnel_ack_applied=True,
        tunnel_status="allocated",
        catalog_certified=True,
        catalog_file_hash=MODEL_DIGEST,
    )
    for override in negatives:
        assert p2_instance_ready(**{**ready, **override}) is False

    lease = {"status": "active"}
    catalog = {"certified": True, "file_hash": MODEL_DIGEST}
    assert p2_instance_ready_from_views(
        lease=lease,
        tunnel={"status": "allocated", "ack_applied": True},
        catalog=catalog,
    )
    assert p2_instance_ready_from_views(
        lease=lease,
        tunnel={"status": "allocated", "ack_applied": False},
        catalog=catalog,
    ) is False
    assert p2_instance_ready_from_views(
        lease=lease, tunnel=None, catalog=catalog
    ) is False


def _ticket_row(body: dict[str, Any], lease_id: str) -> dict[str, Any] | None:
    return next((row for row in body["tickets"] if row["lease_id"] == lease_id), None)


async def test_synthetic_gateway_ticket_after_active(
    http_client, tenant_headers, event_sink
):
    host, active = await run_first_dollar_to_active(http_client, tenant_headers)
    catalog = await catalog_llama_row(http_client)
    tunnel = await host.get_tunnel()
    assert tunnel is not None
    assert p2_instance_ready_from_views(
        lease=active, tunnel=tunnel, catalog=catalog
    )
    assert catalog["certified"] is True
    assert catalog["file_hash"] == MODEL_DIGEST
    assert catalog["image_ref"] == SEEDED_LLAMA_RUNTIME
    assert catalog["tokens_per_sec"] == 12.5

    gateway_headers, gateway_secret = await issue_gateway_secret(
        http_client, tenant_headers
    )
    pulled = await list_gateway_tickets(http_client, gateway_headers)
    row = _ticket_row(pulled, active["id"])
    assert row is not None
    assert row["lease_id"] == active["id"]
    assert row["device_id"] == str(FYBER_AGX_DEVICE_ID)
    assert row["assigned_gateway_id"] == str(FYBER_TEST_GATEWAY_ID)
    assert row["client_address"] == tunnel["client_address"]
    assert row["status"] == "active"
    assert row["ticket"]
    assert "peer_private_key" not in row
    assert "server_private_key" not in row
    assert "assigned_gateway" not in row
    assert gateway_secret not in row["ticket"]

    await assert_chat_instance_not_ready(
        http_client, tenant_headers, lease_id=active["id"]
    )
    assert_prompt_not_on_sink(event_sink, gateway_secret, row["ticket"])


async def test_synthetic_no_ticket_before_active_or_after_ended(
    http_client, tenant_headers, event_sink, app
):
    host = SyntheticHostClient(http_client, tenant_headers)
    await host.enroll(role="host")
    await host.heartbeat()
    gateway_headers, gateway_secret = await issue_gateway_secret(
        http_client, tenant_headers
    )
    before_pay = await list_gateway_tickets(http_client, gateway_headers)
    assert before_pay["tickets"] == []

    await enqueue_path_b(http_client, tenant_headers, host.device_id)
    lease_holder: dict[str, Any] = {}

    async def on_path_b(client: SyntheticHostClient, job: dict[str, Any]) -> None:
        await client.post_result(job["job_id"], passed=True, image_hash=HOST_OS_TELEM)
        lease_holder.update(await offer_and_pay_p2(http_client, tenant_headers))

    await host.run_loop({"path_b": on_path_b}, max_jobs=1)
    starting = await get_lease(http_client, tenant_headers, lease_holder["id"])
    assert starting["status"] == "starting"
    catalog = await catalog_llama_row(http_client)
    from hypermesh_service.tunnels import generate_wg_keypair

    _, host_pub = generate_wg_keypair()
    await host.propose_peer(host_pub)
    tunnel = await host.get_tunnel()
    assert p2_instance_ready_from_views(
        lease=starting, tunnel=tunnel, catalog=catalog
    ) is False
    mid = await list_gateway_tickets(http_client, gateway_headers)
    assert mid["tickets"] == []
    await assert_chat_instance_not_ready(
        http_client, tenant_headers, lease_id=starting["id"]
    )

    async def on_lease_start(client: SyntheticHostClient, job: dict[str, Any]) -> None:
        await client.post_result(job["job_id"], passed=True, image_hash=MODEL_DIGEST)
        await client.ack_tunnel()

    await host.run_loop({"lease_start": on_lease_start})
    active = await get_lease(http_client, tenant_headers, lease_holder["id"])
    live = await list_gateway_tickets(http_client, gateway_headers)
    assert _ticket_row(live, active["id"]) is not None

    ended = await complete_lease(http_client, tenant_headers, active["id"], app=app)
    assert ended["status"] == "ended"
    after = await list_gateway_tickets(http_client, gateway_headers)
    assert after["tickets"] == []
    assert active["id"] in after["revoked_lease_ids"]

    stop = await host.pull_job()
    assert stop is not None
    assert stop["kind"] == "lease_stop"
    assert stop["lease_id"] == active["id"]
    stopped = await host.post_result(stop["job_id"], passed=True, omit_image_hash=True)
    assert stopped["status"] == "passed"
    assert await host.pull_job() is None

    catalog = await catalog_llama_row(http_client)
    tunnel = await host.get_tunnel()
    assert p2_instance_ready_from_views(
        lease=ended, tunnel=tunnel, catalog=catalog
    ) is False
    await assert_chat_instance_not_ready(
        http_client, tenant_headers, lease_id=active["id"]
    )
    assert_prompt_not_on_sink(event_sink, gateway_secret)


@pytest.mark.catalog_gate
async def test_no_eligible_host_is_409(http_client, tenant_headers, app, payment_client):
    store = app.state.hm_store
    store.catalog_for(MARKETPLACE_TENANT_ID)["nobody-runs-this"] = CatalogEntry(
        id="nobody-runs-this",
        tenant_id=MARKETPLACE_TENANT_ID,
        artifact_name="Unhosted weights",
        class_id="agx-large",
        certified=True,
        tokens_per_sec=1,
        per_1k_token_cents=15,
        loaded_hour_min_cents=400,
    )
    resp = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={
            "request_id": str(uuid.uuid4()),
            "kind": "p2_loaded_model",
            "catalog_id": "nobody-runs-this",
            "renter_user_id": DEFAULT_RENTER_SUB,
        },
    )
    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["code"] == "no_eligible_host"
    assert body["detail"] == P2_NOTHING_CERTIFIED
    assert payment_client.calls == []
