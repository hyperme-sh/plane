from __future__ import annotations
from hypermesh_service.seed import LLAMA_8B_HASH
from host_fixture import FYBER_AGX_DEVICE_ID
"""Synthetic first-dollar Hypermesh host-agent harness.

Existing one-shot tests (first_paid_motion, path_b_catalog, plane_role)
stay as-is. This module drives the agent API as a pull loop and a
table-driven negative matrix for the catalog-stamp rules.
"""


from typing import Any

import pytest

from hypermesh_service.events import LEASE_STARTED_V1
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME
from synthetic_host import (
    HOST_OS_TELEM,
    MODEL_DIGEST,
    OCI_PIN,
    SyntheticHostClient,
    assert_chat_instance_not_ready,
    catalog_llama_row,
    enroll_new_device,
    enqueue_path_b,
    get_lease,
    offer_and_pay_p2,
)


pytestmark = [pytest.mark.synthetic, pytest.mark.asyncio]


async def _assert_catalog(
    http, app,
    *,
    certified: bool,
    file_hash: str | None,
    not_hash: str | None = None,
    image_ref: str | None = SEEDED_LLAMA_RUNTIME,
) -> dict[str, Any]:
    if certified:
        row = await catalog_llama_row(http)
    else:
        response = await http.get("/api/v1/hypermesh/catalog")
        assert response.status_code == 200
        assert all(item["id"] != CATALOG_LLAMA_8B for item in response.json())
        row = app.state.hm_store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B].model_dump()
    assert row["id"] == CATALOG_LLAMA_8B
    assert row["certified"] is certified
    assert row["file_hash"] == file_hash
    if not_hash is not None:
        assert row["file_hash"] != not_hash
        assert row.get("image_ref") != not_hash
    assert row.get("image_ref") == image_ref
    return row


async def test_synthetic_first_dollar_host_loop(
    http_client, tenant_headers, event_sink, app
):
    host = SyntheticHostClient(http_client, tenant_headers)
    enrolled = await host.enroll(role="host")
    assert enrolled["role"] == "host"
    assert host.device_id == FYBER_AGX_DEVICE_ID

    beat = await host.heartbeat()
    assert beat["path_b_state"] == "green"
    await _assert_catalog(http_client, app, certified=False, file_hash=LLAMA_8B_HASH)

    await enqueue_path_b(http_client, tenant_headers, host.device_id)

    lease_holder: dict[str, Any] = {}

    async def on_path_b(client: SyntheticHostClient, job: dict[str, Any]) -> None:
        assert job["kind"] == "path_b"
        assert job["suite_id"] == "thin-v1"
        assert job.get("image_ref") in {None, ""}
        result = await client.post_result(
            job["job_id"], passed=True, image_hash=HOST_OS_TELEM
        )
        assert result["status"] == "passed"
        await _assert_catalog(
            http_client, app, certified=False, file_hash=LLAMA_8B_HASH, not_hash=HOST_OS_TELEM
        )
        lease_holder.update(
            await offer_and_pay_p2(http_client, tenant_headers)
        )

    async def on_lease_start(client: SyntheticHostClient, job: dict[str, Any]) -> None:
        assert job["kind"] == "lease_start"
        assert job["catalog_id"] == CATALOG_LLAMA_8B
        assert job["runtime"] == "nvidia"
        assert job["image_ref"] == SEEDED_LLAMA_RUNTIME
        assert job["image_ref"] != MODEL_DIGEST
        result = await client.post_result(
            job["job_id"], passed=True, image_hash=MODEL_DIGEST
        )
        assert result["status"] == "passed"
        await _assert_catalog(
            http_client, app,
            certified=True,
            file_hash=MODEL_DIGEST,
            not_hash=HOST_OS_TELEM,
        )
        still = await get_lease(http_client, tenant_headers, lease_holder["id"])
        assert still["status"] == "starting"
        from hypermesh_service.tunnels import generate_wg_keypair

        _, host_pub = generate_wg_keypair()
        posted = await client.propose_peer(host_pub)
        assert posted["peer_public_key"] == host_pub
        tunnel = await client.get_tunnel()
        assert tunnel is not None
        assert tunnel["status"] == "allocated"
        assert tunnel["peer_public_key"] == host_pub
        assert "peer_private_key" not in tunnel
        await client.ack_tunnel()

    seen = await host.run_loop({"path_b": on_path_b, "lease_start": on_lease_start})
    assert [job["kind"] for job in seen] == ["path_b", "lease_start"]

    active = await get_lease(http_client, tenant_headers, lease_holder["id"])
    assert active["status"] == "active"
    assert LEASE_STARTED_V1 in [e["event_type"] for e in event_sink]
    await _assert_catalog(
        http_client, app, certified=True, file_hash=MODEL_DIGEST, not_hash=HOST_OS_TELEM
    )
    await assert_chat_instance_not_ready(
        http_client, tenant_headers, lease_id=active["id"]
    )
    dumped = str(event_sink)
    assert "secret prompt" not in dumped
    assert "issued_enroll_token" not in dumped


@pytest.mark.parametrize(
    ("case", "job_kind", "image_hash", "omit_hash"),
    [
        ("empty_path_b_omitted", "path_b", None, True),
        ("empty_path_b_blank", "path_b", "", False),
        ("empty_path_b_whitespace", "path_b", "   ", False),
        ("empty_lease_start_omitted", "lease_start", None, True),
        ("empty_lease_start_blank", "lease_start", "", False),
        ("empty_lease_start_whitespace", "lease_start", "   ", False),
    ],
)
async def test_synthetic_empty_image_hash_fails_closed(
    http_client,
    tenant_headers,
    event_sink,
    app,
    case: str,
    job_kind: str,
    image_hash: str | None,
    omit_hash: bool,
):
    del case
    host = SyntheticHostClient(http_client, tenant_headers)
    await host.enroll(role="host")
    await host.heartbeat()
    lease: dict[str, Any] | None = None
    if job_kind == "path_b":
        await enqueue_path_b(http_client, tenant_headers, host.device_id)
    else:
        lease = await offer_and_pay_p2(http_client, tenant_headers)

    async def on_job(client: SyntheticHostClient, job: dict[str, Any]) -> None:
        assert job["kind"] == job_kind
        result = await client.post_result(
            job["job_id"],
            passed=True,
            image_hash=image_hash,
            omit_image_hash=omit_hash,
        )
        assert result["status"] == "failed"
        assert not (result.get("image_hash") or "").strip()

    seen = await host.run_loop({job_kind: on_job})
    assert [job["kind"] for job in seen] == [job_kind]
    await _assert_catalog(http_client, app, certified=lease is not None, file_hash=LLAMA_8B_HASH)
    assert LEASE_STARTED_V1 not in [e["event_type"] for e in event_sink]
    if lease is not None:
        current = await get_lease(http_client, tenant_headers, lease["id"])
        assert current["status"] == "starting"
        await host.ack_tunnel()
        still = await get_lease(http_client, tenant_headers, lease["id"])
        assert still["status"] == "starting"


async def test_synthetic_path_b_host_os_hash_does_not_stamp_catalog(
    http_client, tenant_headers, event_sink, app
):
    host = SyntheticHostClient(http_client, tenant_headers)
    await host.enroll(role="host")
    await host.heartbeat()
    await enqueue_path_b(http_client, tenant_headers, host.device_id)

    async def on_path_b(client: SyntheticHostClient, job: dict[str, Any]) -> None:
        result = await client.post_result(
            job["job_id"], passed=True, image_hash=HOST_OS_TELEM
        )
        assert result["status"] == "passed"

    await host.run_loop({"path_b": on_path_b})
    devices = await http_client.get("/api/v1/hypermesh/devices", headers=tenant_headers)
    seed = next(d for d in devices.json() if d["id"] == str(FYBER_AGX_DEVICE_ID))
    assert seed["path_b_state"] == "green"
    assert seed["last_image_hash"] == HOST_OS_TELEM
    await _assert_catalog(
        http_client, app, certified=False, file_hash=LLAMA_8B_HASH, not_hash=HOST_OS_TELEM
    )
    assert LEASE_STARTED_V1 not in [e["event_type"] for e in event_sink]


async def test_synthetic_lease_start_body_digest_cannot_replace_result_image_hash(
    http_client, tenant_headers, event_sink, app
):
    """Soak stamps file_hash, not job-body image_ref.

    The lease_start body carries the in-repo catalog pin.
    Posting passed=true without a result image_hash must still fail closed.
    The job-body image_ref is not a substitute.
    """

    host = SyntheticHostClient(http_client, tenant_headers)
    await host.enroll(role="host")
    await host.heartbeat()
    first = await offer_and_pay_p2(http_client, tenant_headers)

    async def soak_lease_start(client: SyntheticHostClient, job: dict[str, Any]) -> None:
        assert job["image_ref"] == SEEDED_LLAMA_RUNTIME
        result = await client.post_result(
            job["job_id"], passed=True, image_hash=MODEL_DIGEST
        )
        assert result["status"] == "passed"
        await client.ack_tunnel()

    await host.run_loop({"lease_start": soak_lease_start})
    assert (await get_lease(http_client, tenant_headers, first["id"]))["status"] == "active"
    await _assert_catalog(http_client, app, certified=True, file_hash=MODEL_DIGEST)

    from conftest import mark_reserved_window_delivered
    mark_reserved_window_delivered(app, tenant_headers, first["id"])
    done = await http_client.post(
        f"/api/v1/hypermesh/leases/{first['id']}/complete",
        headers=tenant_headers,
    )
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "ended"

    async def drain_stop(client: SyntheticHostClient, job: dict[str, Any]) -> None:
        await client.post_result(job["job_id"], passed=True, omit_image_hash=True)

    await host.run_loop({"lease_stop": drain_stop})

    second = await offer_and_pay_p2(http_client, tenant_headers)

    async def bare_pass(client: SyntheticHostClient, job: dict[str, Any]) -> None:
        assert job["kind"] == "lease_start"
        # Soft B: soak file_hash must not leak into the job-body OCI pin.
        assert job["image_ref"] == SEEDED_LLAMA_RUNTIME
        assert job["image_ref"] != MODEL_DIGEST
        result = await client.post_result(
            job["job_id"], passed=True, omit_image_hash=True
        )
        assert result["status"] == "failed"
        assert not (result.get("image_hash") or "").strip()

    seen = await host.run_loop({"lease_start": bare_pass})
    assert [job["kind"] for job in seen] == ["lease_start"]
    current = await get_lease(http_client, tenant_headers, second["id"])
    assert current["status"] == "starting"
    await host.ack_tunnel()
    still = await get_lease(http_client, tenant_headers, second["id"])
    assert still["status"] == "starting"
    await _assert_catalog(http_client, app, certified=True, file_hash=MODEL_DIGEST)
    assert [e["event_type"] for e in event_sink].count(LEASE_STARTED_V1) == 1


async def test_synthetic_lease_start_body_uses_catalog_image_ref_not_file_hash(
    http_client, tenant_headers, app
):
    store = app.state.hm_store
    catalog = store.catalog_for(MARKETPLACE_TENANT_ID)
    row = catalog[CATALOG_LLAMA_8B]
    catalog[CATALOG_LLAMA_8B] = row.model_copy(
        update={"image_ref": OCI_PIN, "file_hash": MODEL_DIGEST, "certified": True}
    )
    host = SyntheticHostClient(http_client, tenant_headers)
    await host.enroll(role="host")
    await host.heartbeat()
    await offer_and_pay_p2(http_client, tenant_headers)

    async def on_lease_start(client: SyntheticHostClient, job: dict[str, Any]) -> None:
        assert job["kind"] == "lease_start"
        assert job["image_ref"] == OCI_PIN
        assert job["image_ref"] != MODEL_DIGEST
        await client.post_result(job["job_id"], passed=True, omit_image_hash=True)

    seen = await host.run_loop({"lease_start": on_lease_start})
    assert [job["kind"] for job in seen] == ["lease_start"]
    listed = await catalog_llama_row(http_client)
    assert listed["image_ref"] == OCI_PIN
    assert listed["file_hash"] == MODEL_DIGEST


async def test_synthetic_lease_start_pass_with_oci_image_ref_does_not_mutate_file_hash(
    http_client, tenant_headers, app
):
    """Host certification: echoing job.image_ref as result image_hash must not overwrite GGUF."""

    store = app.state.hm_store
    catalog = store.catalog_for(MARKETPLACE_TENANT_ID)
    row = catalog[CATALOG_LLAMA_8B]
    catalog[CATALOG_LLAMA_8B] = row.model_copy(
        update={"image_ref": OCI_PIN, "file_hash": MODEL_DIGEST, "certified": True}
    )
    host = SyntheticHostClient(http_client, tenant_headers)
    await host.enroll(role="host")
    await host.heartbeat()
    await offer_and_pay_p2(http_client, tenant_headers)

    async def on_lease_start(client: SyntheticHostClient, job: dict[str, Any]) -> None:
        assert job["kind"] == "lease_start"
        assert job["image_ref"] == OCI_PIN
        result = await client.post_result(job["job_id"], passed=True, image_hash=OCI_PIN)
        assert result["status"] == "failed"

    async def on_lease_stop(client: SyntheticHostClient, job: dict[str, Any]) -> None:
        result = await client.post_result(job["job_id"], passed=True)
        assert result["status"] == "passed"
        lease = await get_lease(http_client, tenant_headers, job["lease_id"])
        assert lease["status"] == "failed"

    seen = await host.run_loop({"lease_start": on_lease_start, "lease_stop": on_lease_stop})
    assert [job["kind"] for job in seen] == ["lease_start", "lease_stop"]
    listed = await catalog_llama_row(http_client)
    assert listed["file_hash"] == MODEL_DIGEST
    assert listed["file_hash"] != OCI_PIN
    assert listed["image_ref"] == OCI_PIN
    assert listed["certified"] is True


async def test_synthetic_gateway_enroll_cannot_pull_host_jobs(
    http_client, tenant_headers
):
    host = SyntheticHostClient(http_client, tenant_headers)
    await host.enroll(role="host")
    await enqueue_path_b(http_client, tenant_headers, host.device_id)
    pending = await host.pull_job()
    assert pending is not None and pending["kind"] == "path_b"

    gateway = await enroll_new_device(
        http_client,
        tenant_headers,
        role="gateway",
        serial="SEEED-NX-SYN-ROUTER",
        identity="seeed-j4012-synthetic-gateway",
    )
    assert gateway.role == "gateway"
    host_claim = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=gateway.headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert host_claim.status_code == 403, host_claim.text
    own = await gateway.pull_job()
    assert own is None

    still_host = await host.pull_job()
    assert still_host is not None
    assert still_host["job_id"] == pending["job_id"]
    assert still_host["kind"] == "path_b"
