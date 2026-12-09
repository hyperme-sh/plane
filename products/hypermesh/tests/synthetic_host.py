from __future__ import annotations
from hypermesh_service.seed import LLAMA_8B_HASH
from host_fixture import FYBER_AGX_DEVICE_ID
"""In-process Hypermesh synthetic host-agent client.

Exercises the agent API as a pull loop (enroll → heartbeat → jobs →
result → tunnel ack). Not a live AGX, GHCR pull, Tailscale, or compose
stack. Catalog stamp still follows the catalog qualification rules: Path B host-OS
telem must not stamp; lease_start result ``image_hash`` stamps
``file_hash`` (GGUF / model content). Job-body ``image_ref`` is
``catalog.image_ref`` (runtime tag), not ``file_hash``.
"""


import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME
from conftest import internal_settle_headers, agent_headers, DEFAULT_RENTER_SUB
from conftest import as_operator

HOST_OS_TELEM = "sha256:host-os-telem"
# Soak result / catalog.file_hash (GGUF / model content). Not an OCI pin.
MODEL_DIGEST = LLAMA_8B_HASH
# Synthetic OCI lease_start pin. Distinct from MODEL_DIGEST / file_hash.
OCI_PIN = SEEDED_LLAMA_RUNTIME
HEARTBEAT_MODEL_TELEM = "sha256:telemetry-only-not-cert"

JobHandler = Callable[["SyntheticHostClient", dict[str, Any]], Awaitable[None]]


@dataclass
class SyntheticHostClient:
    """Host-role agent against an in-process Hypermesh ASGI app."""

    http: Any
    tenant_headers: dict[str, str]
    device_id: uuid.UUID = FYBER_AGX_DEVICE_ID
    secret: str | None = None
    role: str | None = None
    handled: list[dict[str, Any]] = field(default_factory=list)

    @property
    def headers(self) -> dict[str, str]:
        if not self.secret:
            raise RuntimeError("enroll before calling agent endpoints")
        return agent_headers(self.tenant_headers, self.secret)

    async def enroll(self, *, role: str = "host") -> dict[str, Any]:
        minted = await self.http.post(
            f"/api/v1/hypermesh/devices/{self.device_id}/enroll-token",
            headers=as_operator(self.tenant_headers),
            json={"role": role},
        )
        assert minted.status_code == 200, minted.text
        assert minted.json()["role"] == role
        enrolled = await self.http.post(
            "/api/v1/hypermesh/agent/enroll",
            headers=self.tenant_headers,
            json={"enroll_token": minted.json()["enroll_token"], "role": role},
        )
        assert enrolled.status_code == 200, enrolled.text
        body = enrolled.json()
        assert body["role"] == role
        secret = body["device_secret"]
        assert secret.startswith("hm_dev_")
        self.secret = secret
        self.role = body["role"]
        self.device_id = uuid.UUID(body["device_id"])
        return body

    async def heartbeat(
        self,
        *,
        image_hash: str | None = HOST_OS_TELEM,
        loaded_model_hash: str | None = HEARTBEAT_MODEL_TELEM,
        uptime_s: int = 12,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"device_id": str(self.device_id), "uptime_s": uptime_s}
        if image_hash is not None:
            body["image_hash"] = image_hash
        if loaded_model_hash is not None:
            body["loaded_model_hash"] = loaded_model_hash
        beat = await self.http.post(
            "/api/v1/hypermesh/agent/heartbeat",
            headers=self.headers,
            json=body,
        )
        assert beat.status_code == 200, beat.text
        return beat.json()

    async def pull_job(self) -> dict[str, Any] | None:
        pulled = await self.http.get(
            "/api/v1/hypermesh/agent/jobs",
            headers=self.headers,
            params={"device_id": str(self.device_id)},
        )
        if pulled.status_code == 204:
            return None
        assert pulled.status_code == 200, pulled.text
        return pulled.json()

    async def post_result(
        self,
        job_id: str,
        *,
        passed: bool,
        image_hash: str | None = None,
        omit_image_hash: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"passed": passed}
        if not omit_image_hash:
            payload["image_hash"] = image_hash
        result = await self.http.post(
            f"/api/v1/hypermesh/agent/jobs/{job_id}/result",
            headers=self.headers,
            json=payload,
        )
        assert result.status_code == 200, result.text
        return result.json()

    async def get_tunnel(self) -> dict[str, Any] | None:
        tunnel = await self.http.get(
            "/api/v1/hypermesh/agent/tunnel",
            headers=self.headers,
        )
        if tunnel.status_code == 204:
            return None
        assert tunnel.status_code == 200, tunnel.text
        return tunnel.json()

    async def propose_peer(self, peer_public_key: str) -> dict[str, Any]:
        posted = await self.http.post(
            "/api/v1/hypermesh/agent/tunnel/peer",
            headers=self.headers,
            json={"peer_public_key": peer_public_key},
        )
        assert posted.status_code == 200, posted.text
        return posted.json()

    async def ack_tunnel(self) -> dict[str, Any]:
        ack = await self.http.post(
            "/api/v1/hypermesh/agent/tunnel/ack",
            headers=self.headers,
            json={"applied": True},
        )
        assert ack.status_code == 200, ack.text
        return ack.json()

    async def run_loop(
        self,
        handlers: dict[str, JobHandler],
        *,
        max_jobs: int = 8,
    ) -> list[dict[str, Any]]:
        """Pull pending jobs and dispatch by kind until the queue is idle."""

        seen: list[dict[str, Any]] = []
        for _ in range(max_jobs):
            job = await self.pull_job()
            if job is None:
                break
            kind = job["kind"]
            handler = handlers.get(kind)
            if handler is None and kind == "path_b":
                await self.post_result(job["job_id"], passed=True, image_hash=HOST_OS_TELEM)
                continue
            if handler is None:
                raise AssertionError(f"unhandled Hypermesh job kind {kind!r}: {job}")
            await handler(self, job)
            seen.append(job)
            self.handled.append(job)
        return seen


async def enqueue_path_b(http, tenant_headers: dict[str, str], device_id: uuid.UUID) -> dict[str, Any]:
    job = await http.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(device_id), "kind": "path_b"},
    )
    assert job.status_code == 201, job.text
    return job.json()


async def offer_and_pay_p2(http, tenant_headers: dict[str, str], *, amount_cents: int = 1800) -> dict[str, Any]:
    renter = uuid.uuid4()
    created = await http.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={
            "request_id": str(uuid.uuid4()), "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B,
            "renter_user_id": DEFAULT_RENTER_SUB,
        },
    )
    assert created.status_code == 201, created.text
    lease = created.json()
    paid = await http.post(
        "/api/v1/hypermesh/internal/payment-succeeded",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={
            "tenant_id": str(MARKETPLACE_TENANT_ID),
            "billing_record_id": lease["billing_record_id"],
            "amount_cents": amount_cents,
            "currency": "usd",
            "user_id": str(renter),
        },
    )
    assert paid.status_code == 200, paid.text
    assert paid.json()["status"] == "starting"
    return paid.json()


async def catalog_llama_row(http) -> dict[str, Any]:
    catalog = await http.get("/api/v1/hypermesh/catalog")
    assert catalog.status_code == 200, catalog.text
    return next(item for item in catalog.json() if item["id"] == CATALOG_LLAMA_8B)


async def get_lease(http, tenant_headers: dict[str, str], lease_id: str) -> dict[str, Any]:
    current = await http.get(
        f"/api/v1/hypermesh/leases/{lease_id}",
        headers=tenant_headers,
    )
    assert current.status_code == 200, current.text
    return current.json()


SECRET_PROMPT = "secret prompt must not be evented"


async def assert_chat_instance_not_ready(
    http, tenant_headers: dict[str, str], *, lease_id: str | None = None
) -> None:
    chat = await http.post(
        "/api/v1/hypermesh/renter/chat/completions",
        headers=tenant_headers,
        json={
            "lease_id": lease_id or str(uuid.uuid4()),
            "model": CATALOG_LLAMA_8B,
            "messages": [{"role": "user", "content": SECRET_PROMPT}],
        },
    )
    assert chat.status_code == 409, chat.text
    assert chat.json()["detail"] == "instance not ready"


def _gateway_headers(tenant_headers: dict[str, str], secret: str) -> dict[str, str]:
    return {**tenant_headers, "Authorization": f"Bearer {secret}"}


async def issue_gateway_secret(http, tenant_headers: dict[str, str]) -> tuple[dict[str, str], str]:
    """Issue hm_gw_ via POST /internal/gateways. List never returns the raw secret."""

    issued = await http.post(
        "/api/v1/hypermesh/internal/gateways",
        headers=internal_settle_headers(uuid.UUID(tenant_headers["X-Tenant-ID"])),
        params={"name": "fyber-test-gateway"},
    )
    assert issued.status_code == 201, issued.text
    secret = issued.json()["service_secret"]
    assert secret.startswith("hm_gw_")
    listed = await http.get("/api/v1/hypermesh/internal/gateways", headers=tenant_headers)
    assert listed.status_code == 200, listed.text
    assert "service_secret" not in listed.text
    assert secret not in listed.text
    return _gateway_headers(tenant_headers, secret), secret


async def list_gateway_tickets(http, gateway_headers: dict[str, str]) -> dict[str, Any]:
    pulled = await http.get(
        "/api/v1/hypermesh/gateway/tickets",
        headers=gateway_headers,
    )
    assert pulled.status_code == 200, pulled.text
    body = pulled.json()
    dumped = pulled.text
    assert "peer_private_key" not in dumped
    assert "server_private_key" not in dumped
    return body


async def complete_lease(http, tenant_headers: dict[str, str], lease_id: str, *, app) -> dict[str, Any]:
    from conftest import mark_reserved_window_delivered
    mark_reserved_window_delivered(app, tenant_headers, lease_id)
    done = await http.post(
        f"/api/v1/hypermesh/leases/{lease_id}/complete",
        headers=tenant_headers,
    )
    assert done.status_code == 200, done.text
    return done.json()


def assert_prompt_not_on_sink(event_sink: list, *secrets: str) -> None:
    dumped = str(event_sink)
    assert SECRET_PROMPT not in dumped
    assert "secret prompt" not in dumped
    for secret in secrets:
        if secret:
            assert secret not in dumped


async def run_first_dollar_to_active(
    http,
    tenant_headers: dict[str, str],
) -> tuple[SyntheticHostClient, dict[str, Any]]:
    """Reuse the first-dollar loop: enroll → path_b → pay → lease_start → stamp → ack → active."""

    host = SyntheticHostClient(http, tenant_headers)
    await host.enroll(role="host")
    await host.heartbeat()
    await enqueue_path_b(http, tenant_headers, host.device_id)
    lease_holder: dict[str, Any] = {}

    async def on_path_b(client: SyntheticHostClient, job: dict[str, Any]) -> None:
        result = await client.post_result(
            job["job_id"], passed=True, image_hash=HOST_OS_TELEM
        )
        assert result["status"] == "passed"
        scored = await client.http.post(
            "/api/v1/hypermesh/agent/scorecard",
            headers=client.headers,
            json={
                "device_id": str(client.device_id),
                "catalog_id": CATALOG_LLAMA_8B,
                "image_hash": HOST_OS_TELEM,
                "runtime": "nvidia",
                "prompt_pack": "pack-v1",
                "image_ref": SEEDED_LLAMA_RUNTIME,
                "sample_ms": 800,
                "decode_tok_s": 12.5,
                "sustained": True,
            },
        )
        assert scored.status_code == 200, scored.text
        lease_holder.update(await offer_and_pay_p2(http, tenant_headers))

    async def on_lease_start(client: SyntheticHostClient, job: dict[str, Any]) -> None:
        result = await client.post_result(
            job["job_id"], passed=True, image_hash=MODEL_DIGEST
        )
        assert result["status"] == "passed"
        from hypermesh_service.tunnels import generate_wg_keypair

        _, host_pub = generate_wg_keypair()
        posted = await client.propose_peer(host_pub)
        assert posted["peer_public_key"] == host_pub
        assert "peer_private_key" not in posted
        await client.ack_tunnel()

    await host.run_loop({"path_b": on_path_b, "lease_start": on_lease_start})
    active = await get_lease(http, tenant_headers, lease_holder["id"])
    assert active["status"] == "active"
    return host, active


def _device_body(serial: str, identity: str, host_org: str, role: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "class_id": "nx-volume",
        "host_org_id": host_org,
        "serial": serial,
        "path_a": {
            "sku": "Super J4012",
            "vendor": "Seeed",
            "module": "Orin NX 16GB",
            "intake_result": "accepted",
            "identity": identity,
        },
    }
    if role is not None:
        body["role"] = role
    return body


async def enroll_new_device(
    http,
    tenant_headers: dict[str, str],
    *,
    role: str,
    serial: str,
    identity: str,
    host_org: str = "f1be0000-1ab5-4000-8000-000000000092",
) -> SyntheticHostClient:
    created = await http.post(
        "/api/v1/hypermesh/devices",
        headers=as_operator(tenant_headers),
        json=_device_body(serial, identity, host_org, role=role),
    )
    assert created.status_code == 201, created.text
    assert created.json()["role"] == role
    enrolled = await http.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={"enroll_token": created.json()["issued_enroll_token"], "role": role},
    )
    assert enrolled.status_code == 200, enrolled.text
    body = enrolled.json()
    assert body["role"] == role
    client = SyntheticHostClient(
        http,
        tenant_headers,
        device_id=uuid.UUID(body["device_id"]),
        secret=body["device_secret"],
        role=body["role"],
    )
    return client
