from __future__ import annotations
from hypermesh_service.seed import LLAMA_8B_HASH
from host_fixture import FYBER_AGX_DEVICE_ID

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from hypermesh_service.domain.models import JobKind
from hypermesh_service.seed import (CATALOG_LLAMA_8B, FYBER_TEST_GATEWAY_ID, MARKETPLACE_TENANT_ID)
from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME
from hypermesh_service.ticket import (
    INSTANCE_NOT_READY,
    TICKET_PURPOSE_IR,
    TICKET_PURPOSE_RENTER,
    TICKET_PURPOSE_SERVICE,
    TicketClaims,
    TicketError,
    TicketNotReady,
    honor_ticket,
    require_ir_chat_purpose,
    require_renter_chat_purpose,
    verify_ticket,
)
from conftest import internal_settle_headers, agent_headers, enroll_seed_secret, DEFAULT_RENTER_SUB
from hypermesh_service.ticket_signing import sign_ticket, signing_key


@pytest.fixture(autouse=True)
def _ed25519_signing_file(monkeypatch, tmp_path):
    import base64
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    seed = bytes(range(32))
    path = tmp_path / "ticket-ed25519"
    path.write_bytes(base64.b64encode(seed))
    monkeypatch.setenv("HYPERMESH_TICKET_ED25519_PRIVATE_KEY_FILE", str(path.resolve()))
    monkeypatch.setenv(
        "HYPERMESH_TICKET_ED25519_PUBLIC_KEY",
        base64.b64encode(
            Ed25519PrivateKey.from_private_bytes(seed)
            .public_key()
            .public_bytes(Encoding.Raw, PublicFormat.Raw)
        ).decode(),
    )
    monkeypatch.delenv("HYPERMESH_DEV", raising=False)
    monkeypatch.delenv("HYPERMESH_TICKET_HMAC_KEY", raising=False)


def _ticket_public():
    return signing_key().public_key()


def _issue(claims):
    return sign_ticket(claims)


def _verify(token, *, gateway_id, now=None, revoked_lease_ids=()):
    return verify_ticket(
        token,
        gateway_id=gateway_id,
        now=now,
        revoked_lease_ids=revoked_lease_ids,
        public_key=_ticket_public(),
    )


def _honor(token, *, gateway_id, now=None, revoked_lease_ids=()):
    return honor_ticket(
        token,
        gateway_id=gateway_id,
        now=now,
        revoked_lease_ids=revoked_lease_ids,
        public_key=_ticket_public(),
    )


def _ed25519_ticket_without_tenant(*, lease_id: uuid.UUID, exp: datetime) -> str:
    """Signed Ed25519 blob with no tid field (verify still yields tenant_id=None)."""
    import base64
    import json

    from hypermesh_ticket import TICKET_PREFIX, TICKET_VERSION

    payload = {
        "v": TICKET_VERSION,
        "lid": str(lease_id),
        "did": str(FYBER_AGX_DEVICE_ID),
        "rid": str(FYBER_TEST_GATEWAY_ID),
        "ca": "10.77.0.2/32",
        "st": "active",
        "pur": TICKET_PURPOSE_RENTER,
        "exp": int(exp.timestamp()),
        "alg": "Ed25519",
    }
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    sig = signing_key().sign(body)

    def _b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")

    return f"{TICKET_PREFIX}.{_b64(body)}.{_b64(sig)}"


def test_job_kind_includes_sell_pause_and_keeps_path_b_distinct():
    assert set(JobKind) == {
        JobKind.PATH_B,
        JobKind.COMPACT_CERT,
        JobKind.LAB_PULL,
        JobKind.INSTANCE_CHECK,
        JobKind.LEASE_START,
        JobKind.LEASE_STOP,
        JobKind.MODEL_EVICT,
        JobKind.SELL_PAUSE,
    }
    assert JobKind.SELL_PAUSE != JobKind.PATH_B
    assert JobKind.SELL_PAUSE.value == "sell_pause"
    assert JobKind.COMPACT_CERT != JobKind.PATH_B
    assert JobKind.COMPACT_CERT.value == "compact_cert"
    assert JobKind.LAB_PULL != JobKind.PATH_B
    assert JobKind.LAB_PULL != JobKind.COMPACT_CERT
    assert JobKind.LAB_PULL.value == "lab_pull"


def test_verify_helper_accepts_valid_ticket_without_get_leases():
    now = datetime.now(UTC)
    claims = TicketClaims(
        lease_id=uuid.uuid4(),
        device_id=FYBER_AGX_DEVICE_ID,
        gateway_id=FYBER_TEST_GATEWAY_ID,
        client_address="10.77.0.2/32",
        status="active",
        exp=now + timedelta(hours=1),
        tenant_id=MARKETPLACE_TENANT_ID,
    )
    token = _issue(claims)
    get_lease = AsyncMock()
    verified = _verify(token, gateway_id=FYBER_TEST_GATEWAY_ID, now=now)
    honored = _honor(token, gateway_id=FYBER_TEST_GATEWAY_ID, now=now)
    assert verified.lease_id == claims.lease_id
    assert honored.client_address == "10.77.0.2/32"
    assert honored.purpose == TICKET_PURPOSE_RENTER
    assert honored.tenant_id == MARKETPLACE_TENANT_ID
    assert honored.chat_upstream() == "http://10.77.0.2:8080/v1/chat/completions"
    require_renter_chat_purpose(honored)
    get_lease.assert_not_called()
    assert honored.contract_id is None


def test_ticket_can_cite_a_contract_id_without_requiring_one():
    now = datetime.now(UTC)
    contract_id = uuid.uuid4()
    claims = TicketClaims(
        lease_id=uuid.uuid4(),
        device_id=FYBER_AGX_DEVICE_ID,
        gateway_id=FYBER_TEST_GATEWAY_ID,
        client_address="10.77.0.2/32",
        status="active",
        exp=now + timedelta(hours=1),
        tenant_id=MARKETPLACE_TENANT_ID,
        contract_id=contract_id,
    )
    token = _issue(claims)
    verified = _verify(token, gateway_id=FYBER_TEST_GATEWAY_ID, now=now)
    assert verified.contract_id == contract_id
    legacy = TicketClaims(
        lease_id=uuid.uuid4(),
        device_id=FYBER_AGX_DEVICE_ID,
        gateway_id=FYBER_TEST_GATEWAY_ID,
        client_address="10.77.0.2/32",
        status="active",
        exp=now + timedelta(hours=1),
        tenant_id=MARKETPLACE_TENANT_ID,
    )
    old = _issue(legacy)
    assert _verify(old, gateway_id=FYBER_TEST_GATEWAY_ID, now=now).contract_id is None


def test_expired_or_revoked_ticket_is_instance_not_ready():
    now = datetime.now(UTC)
    claims = TicketClaims(
        lease_id=uuid.uuid4(),
        device_id=FYBER_AGX_DEVICE_ID,
        gateway_id=FYBER_TEST_GATEWAY_ID,
        client_address="10.77.0.2/32",
        status="active",
        exp=now - timedelta(seconds=1),
        tenant_id=MARKETPLACE_TENANT_ID,
    )
    expired = _issue(claims)
    with pytest.raises(TicketNotReady) as expired_exc:
        _honor(expired, gateway_id=FYBER_TEST_GATEWAY_ID, now=now)
    assert expired_exc.value.status_code == 409
    assert expired_exc.value.detail == INSTANCE_NOT_READY

    live = TicketClaims(
        lease_id=uuid.uuid4(),
        device_id=FYBER_AGX_DEVICE_ID,
        gateway_id=FYBER_TEST_GATEWAY_ID,
        client_address="10.77.0.2/32",
        status="active",
        exp=now + timedelta(hours=1),
        tenant_id=MARKETPLACE_TENANT_ID,
    )
    token = _issue(live)
    with pytest.raises(TicketNotReady) as revoked_exc:
        _honor(
            token,
            gateway_id=FYBER_TEST_GATEWAY_ID,
            now=now,
            revoked_lease_ids={live.lease_id},
        )
    assert revoked_exc.value.status_code == 409
    assert revoked_exc.value.detail == INSTANCE_NOT_READY

    with pytest.raises(TicketNotReady):
        _honor(token, gateway_id=uuid.uuid4(), now=now)


def test_ticket_dependency_has_no_hmac_signing_api():
    from hypermesh_service import ticket

    assert not hasattr(ticket, "ticket_hmac_key")


def test_missing_purpose_defaults_to_renter_so_checkout_stays_live():
    now = datetime.now(UTC)
    claims = TicketClaims(
        lease_id=uuid.uuid4(),
        device_id=FYBER_AGX_DEVICE_ID,
        gateway_id=FYBER_TEST_GATEWAY_ID,
        client_address="10.77.0.2/32",
        status="active",
        exp=now + timedelta(hours=1),
        tenant_id=MARKETPLACE_TENANT_ID,
    )
    token = _issue(claims)
    verified = _verify(token, gateway_id=FYBER_TEST_GATEWAY_ID, now=now)
    assert verified.purpose == TICKET_PURPOSE_RENTER
    require_renter_chat_purpose(verified)


def test_service_purpose_is_on_the_ticket_and_passes_renter_chat():
    now = datetime.now(UTC)
    claims = TicketClaims(
        lease_id=uuid.uuid4(),
        device_id=FYBER_AGX_DEVICE_ID,
        gateway_id=FYBER_TEST_GATEWAY_ID,
        client_address="10.77.0.2/32",
        status="active",
        exp=now + timedelta(hours=1),
        purpose=TICKET_PURPOSE_SERVICE,
        tenant_id=MARKETPLACE_TENANT_ID,
    )
    token = _issue(claims)
    verified = _verify(token, gateway_id=FYBER_TEST_GATEWAY_ID, now=now)
    assert verified.purpose == TICKET_PURPOSE_SERVICE
    require_renter_chat_purpose(verified)


def test_ir_purpose_verifies_but_renter_chat_rejects_with_instance_not_ready():
    now = datetime.now(UTC)
    claims = TicketClaims(
        lease_id=uuid.uuid4(),
        device_id=FYBER_AGX_DEVICE_ID,
        gateway_id=FYBER_TEST_GATEWAY_ID,
        client_address="10.77.0.2/32",
        status="active",
        exp=now + timedelta(hours=1),
        purpose=TICKET_PURPOSE_IR,
        tenant_id=MARKETPLACE_TENANT_ID,
    )
    token = _issue(claims)
    verified = _verify(token, gateway_id=FYBER_TEST_GATEWAY_ID, now=now)
    assert verified.purpose == TICKET_PURPOSE_IR
    with pytest.raises(TicketNotReady) as exc:
        require_renter_chat_purpose(verified)
    assert exc.value.status_code == 409
    assert exc.value.detail == INSTANCE_NOT_READY
    assert "ir" not in str(exc.value).lower()
    require_ir_chat_purpose(verified)


def test_purpose_from_authorization_reads_exchange_jwt():
    from api.infrastructure.security.api_key_exchange_jwt import mint_api_key_session_jwt
    from hypermesh_service.ticket import purpose_from_authorization

    token = mint_api_key_session_jwt(
        key_record_id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        scopes=[],
        purpose="service",
    )
    assert purpose_from_authorization(f"Bearer {token}") == TICKET_PURPOSE_SERVICE
    ir_token = mint_api_key_session_jwt(
        key_record_id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        scopes=[],
        purpose="ir",
    )
    assert purpose_from_authorization(f"Bearer {ir_token}") == TICKET_PURPOSE_IR
    assert purpose_from_authorization("Bearer pk_test.renter-key") is None


def test_issue_requires_tenant_and_missing_tid_does_not_bind():
    from hypermesh_service.ticket import require_ticket_tenant

    now = datetime.now(UTC)
    with pytest.raises(TicketError, match="tenant_id is required"):
        _issue(
            TicketClaims(
                lease_id=uuid.uuid4(),
                device_id=FYBER_AGX_DEVICE_ID,
                gateway_id=FYBER_TEST_GATEWAY_ID,
                client_address="10.77.0.2/32",
                status="active",
                exp=now + timedelta(hours=1),
            )
        )

    token = _ed25519_ticket_without_tenant(
        lease_id=uuid.uuid4(), exp=now + timedelta(hours=1)
    )
    claims = _verify(token, gateway_id=FYBER_TEST_GATEWAY_ID, now=now)
    assert claims.tenant_id is None
    with pytest.raises(TicketNotReady):
        require_ticket_tenant(claims, MARKETPLACE_TENANT_ID)


def test_unknown_purpose_is_malformed():
    now = datetime.now(UTC)
    with pytest.raises(TicketError):
        _issue(
            TicketClaims(
                lease_id=uuid.uuid4(),
                device_id=FYBER_AGX_DEVICE_ID,
                gateway_id=FYBER_TEST_GATEWAY_ID,
                client_address="10.77.0.2/32",
                status="active",
                exp=now + timedelta(hours=1),
                purpose="workspace",
                tenant_id=MARKETPLACE_TENANT_ID,
            )
        )


async def _offer_and_pay(
    http_client, tenant_headers, *, renter: uuid.UUID, purpose: str | None = None
) -> dict:
    body = {"request_id": str(uuid.uuid4()),
        "kind": "p2_loaded_model",
        "catalog_id": CATALOG_LLAMA_8B,
        "renter_user_id": DEFAULT_RENTER_SUB,
        "reserved_hours": 1,
    }
    if purpose is not None:
        body["purpose"] = purpose
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=body,
    )
    assert created.status_code == 201, created.text
    lease = created.json()
    paid = await http_client.post(
        "/api/v1/hypermesh/internal/payment-succeeded",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={
            "tenant_id": str(MARKETPLACE_TENANT_ID),
            "billing_record_id": lease["billing_record_id"],
            "amount_cents": 1800,
            "currency": "usd",
            "user_id": str(renter),
        },
    )
    assert paid.status_code == 200, paid.text
    assert paid.json()["status"] == "starting"
    return lease


async def _activate(http_client, tenant_headers, lease_id: str, headers: dict) -> dict:
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert pulled.status_code == 200, pulled.text
    start_job = pulled.json()
    assert start_job["kind"] == "lease_start"
    assert start_job["lease_id"] == lease_id
    assert start_job.get("ticket") in {None, ""}
    await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{start_job['job_id']}/result",
        headers=headers,
        json={"passed": True, "image_hash": LLAMA_8B_HASH},
    )
    ack = await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/ack",
        headers=headers,
        json={"applied": True},
    )
    assert ack.status_code == 200, ack.text
    current = await http_client.get(
        f"/api/v1/hypermesh/leases/{lease_id}",
        headers=tenant_headers,
    )
    assert current.json()["status"] == "active"
    return start_job


async def _gateway_headers(http_client, tenant_headers) -> tuple[dict[str, str], str]:
    issued = await http_client.post(
        "/api/v1/hypermesh/internal/gateways",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        params={"name": "fyber-test-gateway"},
    )
    assert issued.status_code == 201, issued.text
    secret = issued.json()["service_secret"]
    assert secret.startswith("hm_gw_")
    listed = await http_client.get("/api/v1/hypermesh/internal/gateways", headers=tenant_headers)
    assert listed.status_code == 200
    assert "service_secret" not in listed.text
    assert secret not in listed.text
    return agent_headers(tenant_headers, secret), secret


@pytest.mark.asyncio
async def test_ticket_issued_when_lease_becomes_active(
    http_client, tenant_headers, event_sink
):
    renter = uuid.uuid4()
    lease = await _offer_and_pay(http_client, tenant_headers, renter=renter)
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    from hypermesh_service.tunnels import generate_wg_keypair

    _, host_pub = generate_wg_keypair()
    posted = await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/peer",
        headers=headers,
        json={"peer_public_key": host_pub},
    )
    assert posted.status_code == 200, posted.text
    tunnel = await http_client.get("/api/v1/hypermesh/agent/tunnel", headers=headers)
    assert tunnel.status_code == 200
    assert tunnel.json()["peer_public_key"] == host_pub
    tunnel_body = tunnel.json()
    assert set(tunnel_body) == {
        "tunnel_id",
        "lease_id",
        "status",
        "endpoint",
        "server_public_key",
        "peer_public_key",
        "allowed_ips",
        "client_address",
    }
    await _activate(http_client, tenant_headers, lease["id"], headers)

    gateway_headers, gateway_secret = await _gateway_headers(http_client, tenant_headers)
    pulled = await http_client.get(
        "/api/v1/hypermesh/gateway/tickets",
        headers=gateway_headers,
    )
    assert pulled.status_code == 200, pulled.text
    body = pulled.json()
    assert len(body["tickets"]) == 1
    row = body["tickets"][0]
    assert row["lease_id"] == lease["id"]
    assert row["device_id"] == str(FYBER_AGX_DEVICE_ID)
    assert row["assigned_gateway_id"] == str(FYBER_TEST_GATEWAY_ID)
    assert row["client_address"] == tunnel_body["client_address"]
    assert row["status"] == "active"
    assert row["path_b_state"] == "green"
    assert row["ticket"]
    assert body["key_fingerprints"] == []
    assert body["ir_key_fingerprints"] == []
    assert "peer_private_key" not in row
    assert gateway_secret not in row["ticket"]

    honored = honor_ticket(row["ticket"], gateway_id=FYBER_TEST_GATEWAY_ID)
    assert honored.lease_id == uuid.UUID(lease["id"])
    assert honored.tenant_id == MARKETPLACE_TENANT_ID
    assert honored.purpose == TICKET_PURPOSE_RENTER
    assert row.get("purpose", TICKET_PURPOSE_RENTER) == TICKET_PURPOSE_RENTER
    assert lease["contract_id"]
    assert honored.contract_id == uuid.UUID(lease["contract_id"])
    require_renter_chat_purpose(honored)
    dumped = str(event_sink)
    assert row["ticket"] not in dumped
    assert "test-plane-hypermesh-ticket-hmac" not in dumped
    assert "dev-only-hypermesh-ticket-hmac" not in dumped


@pytest.mark.asyncio
async def test_service_purpose_is_stamped_on_issued_ticket(
    http_client, tenant_headers
):
    renter = uuid.uuid4()
    lease = await _offer_and_pay(
        http_client, tenant_headers, renter=renter, purpose="service"
    )
    assert lease["purpose"] == TICKET_PURPOSE_SERVICE
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    await _activate(http_client, tenant_headers, lease["id"], headers)
    gateway_headers, _ = await _gateway_headers(http_client, tenant_headers)
    pulled = await http_client.get(
        "/api/v1/hypermesh/gateway/tickets",
        headers=gateway_headers,
    )
    row = pulled.json()["tickets"][0]
    assert row["purpose"] == TICKET_PURPOSE_SERVICE
    honored = honor_ticket(row["ticket"], gateway_id=FYBER_TEST_GATEWAY_ID)
    assert honored.purpose == TICKET_PURPOSE_SERVICE
    require_renter_chat_purpose(honored)


@pytest.mark.asyncio
async def test_ticket_rides_lease_start_result_when_ack_already_applied(
    http_client, tenant_headers
):
    renter = uuid.uuid4()
    lease = await _offer_and_pay(http_client, tenant_headers, renter=renter)
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    start_job = pulled.json()
    ack = await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/ack",
        headers=headers,
        json={"applied": True},
    )
    assert ack.status_code == 200
    result = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{start_job['job_id']}/result",
        headers=headers,
        json={"passed": True, "image_hash": LLAMA_8B_HASH},
    )
    assert result.status_code == 200
    assert result.json()["status"] == "passed"
    assert result.json()["ticket"]
    honored = honor_ticket(result.json()["ticket"], gateway_id=FYBER_TEST_GATEWAY_ID)
    assert honored.purpose == TICKET_PURPOSE_RENTER


@pytest.mark.asyncio
async def test_renter_chat_completions_is_not_the_chat_path(http_client, tenant_headers):
    unknown = await http_client.post(
        "/api/v1/hypermesh/renter/chat/completions",
        headers=tenant_headers,
        json={
            "lease_id": str(uuid.uuid4()),
            "model": CATALOG_LLAMA_8B,
            "messages": [{"role": "user", "content": "secret prompt must not be evented"}],
        },
    )
    assert unknown.status_code == 409
    assert unknown.json()["detail"] == INSTANCE_NOT_READY
    listed = await http_client.get("/api/v1/hypermesh/leases", headers=tenant_headers)
    assert listed.json() == []


@pytest.mark.asyncio
async def test_gateway_ticket_pull_requires_hm_gw(http_client, tenant_headers):
    denied = await http_client.get(
        "/api/v1/hypermesh/gateway/tickets",
        headers=tenant_headers,
    )
    assert denied.status_code == 401
    secret = await enroll_seed_secret(http_client, tenant_headers)
    host = await http_client.get(
        "/api/v1/hypermesh/gateway/tickets",
        headers=agent_headers(tenant_headers, secret),
    )
    assert host.status_code == 401


@pytest.mark.asyncio
async def test_empty_digest_does_not_issue_ticket(http_client, tenant_headers, event_sink):
    renter = uuid.uuid4()
    lease = await _offer_and_pay(http_client, tenant_headers, renter=renter)
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    start_job = pulled.json()
    assert start_job["image_ref"] == SEEDED_LLAMA_RUNTIME
    bare_pass = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{start_job['job_id']}/result",
        headers=headers,
        json={"passed": True},
    )
    assert bare_pass.status_code == 200
    assert bare_pass.json()["status"] == "failed"
    await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/ack",
        headers=headers,
        json={"applied": True},
    )
    current = await http_client.get(
        f"/api/v1/hypermesh/leases/{lease['id']}",
        headers=tenant_headers,
    )
    assert current.json()["status"] == "starting"
    gateway_headers, _ = await _gateway_headers(http_client, tenant_headers)
    tickets = await http_client.get(
        "/api/v1/hypermesh/gateway/tickets",
        headers=gateway_headers,
    )
    assert tickets.json()["tickets"] == []
    from hypermesh_service.events import LEASE_STARTED_V1

    assert LEASE_STARTED_V1 not in [e["event_type"] for e in event_sink]


@pytest.mark.asyncio
async def test_revoked_ticket_after_lease_stop_is_not_ready(
    http_client, tenant_headers, app
):
    renter = uuid.uuid4()
    lease = await _offer_and_pay(http_client, tenant_headers, renter=renter)
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    await _activate(http_client, tenant_headers, lease["id"], headers)
    gateway_headers, _ = await _gateway_headers(http_client, tenant_headers)
    before = await http_client.get(
        "/api/v1/hypermesh/gateway/tickets",
        headers=gateway_headers,
    )
    token = before.json()["tickets"][0]["ticket"]
    honor_ticket(token, gateway_id=FYBER_TEST_GATEWAY_ID)

    from conftest import mark_reserved_window_delivered
    mark_reserved_window_delivered(app, tenant_headers, lease["id"])
    done = await http_client.post(
        f"/api/v1/hypermesh/leases/{lease['id']}/complete",
        headers=tenant_headers,
    )
    assert done.status_code == 200
    assert done.json()["status"] == "ended"
    after = await http_client.get(
        "/api/v1/hypermesh/gateway/tickets",
        headers=gateway_headers,
    )
    body = after.json()
    assert body["tickets"] == []
    assert lease["id"] in body["revoked_lease_ids"]
    with pytest.raises(TicketNotReady) as exc:
        honor_ticket(
            token,
            gateway_id=FYBER_TEST_GATEWAY_ID,
            revoked_lease_ids={uuid.UUID(lease_id) for lease_id in body["revoked_lease_ids"]},
        )
    assert exc.value.status_code == 409
    assert exc.value.detail == INSTANCE_NOT_READY

    from hypermesh_service.tunnels import generate_wg_keypair

    _, host_pub = generate_wg_keypair()
    posted = await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/peer",
        headers=headers,
        json={"peer_public_key": host_pub},
    )
    assert posted.status_code == 200, posted.text
    tunnel = await http_client.get("/api/v1/hypermesh/agent/tunnel", headers=headers)
    assert tunnel.status_code == 200
    stopped = tunnel.json()
    assert stopped["status"] == "allocated"
    assert stopped["peer_public_key"] == host_pub
    assert "peer_private_key" not in stopped


@pytest.mark.asyncio
async def test_failed_benchmark_preserves_already_issued_lease_ticket(http_client, tenant_headers):
    renter = uuid.uuid4()
    lease = await _offer_and_pay(http_client, tenant_headers, renter=renter)
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    await _activate(http_client, tenant_headers, lease["id"], headers)
    gateway_headers, _ = await _gateway_headers(http_client, tenant_headers)
    before = await http_client.get(
        "/api/v1/hypermesh/gateway/tickets",
        headers=gateway_headers,
    )
    token = before.json()["tickets"][0]["ticket"]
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
    after = await http_client.get(
        "/api/v1/hypermesh/gateway/tickets",
        headers=gateway_headers,
    )
    assert after.status_code == 200, after.text
    revoked = {uuid.UUID(value) for value in after.json()["revoked_lease_ids"]}
    claims = honor_ticket(token, gateway_id=FYBER_TEST_GATEWAY_ID, revoked_lease_ids=revoked)
    assert str(claims.lease_id) == lease["id"]
    assert [row["lease_id"] for row in after.json()["tickets"]] == [lease["id"]]
    current = await http_client.get(
        f"/api/v1/hypermesh/leases/{lease['id']}",
        headers=tenant_headers,
    )
    assert current.json()["status"] == "active"


@pytest.mark.asyncio
async def test_missing_signing_key_leaves_starting_lease_retryable(
    http_client, tenant_headers, event_sink, monkeypatch
):
    lease = await _offer_and_pay(http_client, tenant_headers, renter=uuid.uuid4())
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    monkeypatch.delenv("HYPERMESH_TICKET_HMAC_KEY", raising=False)
    import os
    source = os.environ["HYPERMESH_TICKET_ED25519_PRIVATE_KEY_FILE"]
    monkeypatch.delenv("HYPERMESH_TICKET_ED25519_PRIVATE_KEY_FILE")
    with pytest.raises(TicketError, match="HYPERMESH_TICKET_ED25519_PRIVATE_KEY_FILE"):
        await _activate(http_client, tenant_headers, lease["id"], headers)
    current = await http_client.get(
        f"/api/v1/hypermesh/leases/{lease['id']}", headers=tenant_headers
    )
    assert current.json()["status"] == "starting"
    assert current.json()["activated_at"] is None
    gateway_headers, _ = await _gateway_headers(http_client, tenant_headers)
    tickets = await http_client.get(
        "/api/v1/hypermesh/gateway/tickets", headers=gateway_headers
    )
    assert tickets.json()["tickets"] == []

    monkeypatch.setenv("HYPERMESH_TICKET_ED25519_PRIVATE_KEY_FILE", source)
    ack = await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/ack", headers=headers,
        json={"applied": True},
    )
    assert ack.status_code == 200, ack.text
    current = await http_client.get(
        f"/api/v1/hypermesh/leases/{lease['id']}", headers=tenant_headers
    )
    assert current.json()["status"] == "active"
    assert current.json()["activated_at"] is not None
    tickets = await http_client.get(
        "/api/v1/hypermesh/gateway/tickets", headers=gateway_headers
    )
    assert [row["lease_id"] for row in tickets.json()["tickets"]] == [lease["id"]]
