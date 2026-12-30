from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID
"""Renter host chooser: GET /renter/hosts + LeaseCreate.device_id bind."""


from payment_owner_fixture import settled_payment
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from controlplane_events.payloads.payment_events import PaymentSucceededPayload
from pydantic import ValidationError

from hypermesh_service.domain.models import (
    DeviceHealth,
    JobKind,
    JobStatus,
    Lease,
    LeaseCreate,
    LeaseKind,
    LeaseStatus,
    LoadedInstanceState,
    P2_NOTHING_CERTIFIED,
    PathBState,
    PlaneRole,
    SellState,
)
from hypermesh_service.lab_pull_disk import lab_pull_bytes_required
from hypermesh_service.leases import (
    _device_matches_p2,
    apply_payment_succeeded,
    list_renter_host_devices,
)
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.store import new_seeded_store
from conftest import DEFAULT_RENTER_SUB


RENTER_HOST_KEYS = {
    "qualified_protection_modes",
    "device_id",
    "public_label",
    "class_id",
    "certified",
    "online",
    "sell_state",
    "certified_catalog_ids",
}
FORBIDDEN_HOST_KEYS = {
    "serial",
    "site_id",
    "host_org_id",
    "tenant_id",
    "usdc_pubkey",
    "enroll_token_prefix",
    "credential_prefix",
    "path_a",
    "peer_private_key",
    "loaded_catalog_id",
    "last_image_hash",
}


def _p2_renter_body(**extra: object) -> dict[str, object]:
    body: dict[str, object] = {"request_id": str(uuid.uuid4()),
        "kind": "p2_loaded_model",
        "catalog_id": CATALOG_LLAMA_8B,
        "renter_user_id": DEFAULT_RENTER_SUB,
        "purpose": "renter",
    }
    body.update(extra)
    return body


def _mark_seed(
    app,
    *,
    sell_state: SellState = SellState.SELLING,
    heartbeat: bool = True,
    role: PlaneRole = PlaneRole.HOST,
    loaded_catalog_id: str | None = CATALOG_LLAMA_8B,
    loaded_instance_state: LoadedInstanceState = LoadedInstanceState.GREEN,
    path_b_state: PathBState = PathBState.GREEN,
    enrolled: bool = True,
) -> None:
    store = app.state.hm_store
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device.model_copy(
        update={
            "sell_state": sell_state,
            "last_heartbeat_at": datetime.now(UTC) if heartbeat else None,
            "role": role,
            "loaded_catalog_id": loaded_catalog_id,
            "loaded_instance_state": loaded_instance_state,
            "path_b_state": path_b_state,
            "enrolled": enrolled,
        }
    )


def test_renter_purpose_requires_device_id_on_lease_create():
    with pytest.raises(ValidationError) as exc:
        LeaseCreate(request_id=uuid.uuid4(),
            kind=LeaseKind.P2_LOADED_MODEL,
            catalog_id=CATALOG_LLAMA_8B,
            renter_user_id=uuid.uuid4(),
            purpose="renter",
        )
    assert "device_id" in str(exc.value)
    chosen = LeaseCreate(request_id=uuid.uuid4(),
        kind=LeaseKind.P2_LOADED_MODEL,
        catalog_id=CATALOG_LLAMA_8B,
        renter_user_id=uuid.uuid4(),
        purpose="renter",
        device_id=FYBER_AGX_DEVICE_ID,
    )
    assert chosen.device_id == FYBER_AGX_DEVICE_ID


def _mark_store(
    store,
    *,
    sell_state: SellState = SellState.SELLING,
    loaded_catalog_id: str | None = CATALOG_LLAMA_8B,
    loaded_instance_state: LoadedInstanceState = LoadedInstanceState.GREEN,
) -> None:
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device.model_copy(
        update={
            "sell_state": sell_state,
            "loaded_catalog_id": loaded_catalog_id,
            "loaded_instance_state": loaded_instance_state,
        }
    )


def test_catalog_filter_reuses_device_matches_p2():
    store = new_seeded_store()
    _mark_store(store)
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    assert _device_matches_p2(device, CATALOG_LLAMA_8B)
    listed = list_renter_host_devices(store, MARKETPLACE_TENANT_ID, CATALOG_LLAMA_8B)
    assert [row.id for row in listed] == [FYBER_AGX_DEVICE_ID]
    _mark_store(store, loaded_catalog_id="other-weights")
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    assert not _device_matches_p2(device, CATALOG_LLAMA_8B)
    assert list_renter_host_devices(store, MARKETPLACE_TENANT_ID, CATALOG_LLAMA_8B) == []
    unbound = list_renter_host_devices(store, MARKETPLACE_TENANT_ID, None)
    assert [row.id for row in unbound] == [FYBER_AGX_DEVICE_ID]


def test_private_placement_accepts_unadvertised_hosts_and_refuses_paused_hosts():
    store = new_seeded_store()
    _mark_store(store, sell_state=SellState.NA)
    args = (store, MARKETPLACE_TENANT_ID, CATALOG_LLAMA_8B)
    assert list_renter_host_devices(*args) == []
    assert list_renter_host_devices(*args, private_owner_device=uuid.uuid4()) == []
    available, = list_renter_host_devices(*args, private_owner_device=FYBER_AGX_DEVICE_ID)
    assert available.id == FYBER_AGX_DEVICE_ID
    _mark_store(store, sell_state=SellState.PAUSED)
    assert list_renter_host_devices(*args, private_owner_device=FYBER_AGX_DEVICE_ID) == []


@pytest.mark.asyncio
async def test_renter_hosts_lists_selling_host_without_console_fields(
    http_client, tenant_headers, app
):
    empty = await http_client.get(
        "/api/v1/hypermesh/renter/hosts", headers=tenant_headers
    )
    assert empty.status_code == 200, empty.text
    assert empty.json() == []

    _mark_seed(app)
    listed = await http_client.get(
        "/api/v1/hypermesh/renter/hosts", headers=tenant_headers
    )
    assert listed.status_code == 200, listed.text
    rows = listed.json()
    assert len(rows) == 1
    row = rows[0]
    assert set(row) == RENTER_HOST_KEYS
    for key in FORBIDDEN_HOST_KEYS:
        assert key not in row
    assert row["device_id"] == str(FYBER_AGX_DEVICE_ID)
    assert row["class_id"] == "agx-large"
    assert row["public_label"] == f"agx-large {str(FYBER_AGX_DEVICE_ID)[:8]}"
    assert row["certified"] is True
    assert row["online"] is True
    assert row["sell_state"] == "selling"
    assert row["certified_catalog_ids"] == []
    assert "FYBER-AGX" not in listed.text
    assert "FyberHmHostUsdc" not in listed.text


@pytest.mark.asyncio
async def test_renter_hosts_catalog_id_uses_p2_match_and_selling(
    http_client, tenant_headers, app
):
    _mark_seed(app, heartbeat=False)
    bound = await http_client.get(
        "/api/v1/hypermesh/renter/hosts",
        headers=tenant_headers,
        params={"catalog_id": CATALOG_LLAMA_8B},
    )
    assert bound.status_code == 200
    assert [row["device_id"] for row in bound.json()] == [str(FYBER_AGX_DEVICE_ID)]
    assert bound.json()[0]["online"] is False

    miss = await http_client.get(
        "/api/v1/hypermesh/renter/hosts",
        headers=tenant_headers,
        params={"catalog_id": "nobody-runs-this"},
    )
    assert miss.status_code == 200
    assert miss.json() == []

    _mark_seed(app, sell_state=SellState.PAUSED)
    paused = await http_client.get(
        "/api/v1/hypermesh/renter/hosts",
        headers=tenant_headers,
        params={"catalog_id": CATALOG_LLAMA_8B},
    )
    assert paused.json() == []

    _mark_seed(app, role=PlaneRole.GATEWAY)
    gateway = await http_client.get(
        "/api/v1/hypermesh/renter/hosts", headers=tenant_headers
    )
    assert gateway.json() == []


@pytest.mark.asyncio
async def test_renter_hosts_omitted_catalog_has_no_model_bind(
    http_client, tenant_headers, app
):
    _mark_seed(app, loaded_catalog_id="other-weights", heartbeat=False)
    unbound = await http_client.get(
        "/api/v1/hypermesh/renter/hosts", headers=tenant_headers
    )
    assert [row["device_id"] for row in unbound.json()] == [str(FYBER_AGX_DEVICE_ID)]
    bound = await http_client.get(
        "/api/v1/hypermesh/renter/hosts",
        headers=tenant_headers,
        params={"catalog_id": CATALOG_LLAMA_8B},
    )
    assert bound.json() == []


@pytest.mark.asyncio
async def test_renter_lease_device_id_422_and_409_and_bind(
    http_client, tenant_headers, app, payment_client
):
    missing = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_p2_renter_body(),
    )
    assert missing.status_code == 422, missing.text
    assert "device_id" in missing.text

    _mark_seed(app, sell_state=SellState.NA)
    rejected = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_p2_renter_body(device_id=str(FYBER_AGX_DEVICE_ID)),
    )
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["detail"] == P2_NOTHING_CERTIFIED

    _mark_seed(app)
    other = uuid.uuid4()
    no_pick = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_p2_renter_body(device_id=str(other)),
    )
    assert no_pick.status_code == 409, no_pick.text
    assert no_pick.json()["detail"] == P2_NOTHING_CERTIFIED

    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_p2_renter_body(device_id=str(FYBER_AGX_DEVICE_ID)),
    )
    assert created.status_code == 201, created.text
    lease = created.json()
    assert lease["status"] == "offered"
    assert lease["device_id"] == str(FYBER_AGX_DEVICE_ID)
    assert lease["purpose"] == "renter"
    assert lease["billing_record_id"]
    assert payment_client.calls
    assert payment_client.calls[0]["metadata"]["lease_id"] == lease["id"]


@pytest.mark.asyncio
async def test_renter_hosts_does_not_change_catalog(http_client, tenant_headers, app):
    before = await http_client.get("/api/v1/hypermesh/catalog", headers=tenant_headers)
    _mark_seed(app)
    after = await http_client.get("/api/v1/hypermesh/catalog", headers=tenant_headers)
    assert before.status_code == 200
    assert after.json() == before.json()
    assert CATALOG_LLAMA_8B not in {row["id"] for row in after.json()}


GIB = 1024**3
# 20 GiB fits agx-large (60 GiB usable) and does not fit nx-volume (14 GiB usable).
_MODEL_BYTES = 20 * GIB


def _set_catalog_size(store, size: int) -> None:
    catalog = store.catalog_for(MARKETPLACE_TENANT_ID)
    row = catalog[CATALOG_LLAMA_8B]
    catalog[CATALOG_LLAMA_8B] = row.model_copy(update={"size_bytes": size})


def _set_disk(store, device_id: uuid.UUID, *, free: int, evictable: int | None) -> None:
    store.device_health_for(MARKETPLACE_TENANT_ID)[device_id] = DeviceHealth(
        device_id=device_id,
        tenant_id=MARKETPLACE_TENANT_ID,
        disk_free_bytes=free,
        model_cache_evictable_bytes=evictable,
        received_at=datetime.now(UTC),
    )


def _selling_cold(store, **updates: object):
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    fields: dict[str, object] = {
        "sell_state": SellState.SELLING,
        "last_heartbeat_at": datetime.now(UTC),
        "role": PlaneRole.HOST,
        "loaded_catalog_id": None,
        "loaded_instance_state": LoadedInstanceState.NONE,
        "path_b_state": PathBState.GREEN,
        "enrolled": True,
        "class_id": "agx-large",
    }
    fields.update(updates)
    updated = device.model_copy(update=fields)
    store.devices_for(MARKETPLACE_TENANT_ID)[updated.id] = updated
    return updated


def _ids(store, catalog_id: str | None = CATALOG_LLAMA_8B) -> list[uuid.UUID]:
    return [row.id for row in list_renter_host_devices(store, MARKETPLACE_TENANT_ID, catalog_id)]


def test_cold_capable_host_is_listed_and_unfit_host_is_not():
    store = new_seeded_store()
    _set_catalog_size(store, _MODEL_BYTES)
    device = _selling_cold(store)
    needed = lab_pull_bytes_required(_MODEL_BYTES)
    _set_disk(store, device.id, free=GIB, evictable=needed - GIB)
    assert _ids(store) == [FYBER_AGX_DEVICE_ID]

    _set_disk(store, device.id, free=GIB, evictable=None)
    assert _ids(store) == []

    _selling_cold(store, class_id="nx-volume")
    _set_disk(store, device.id, free=needed, evictable=None)
    assert _ids(store) == []


def test_loaded_host_sorts_before_a_cold_capable_host():
    store = new_seeded_store()
    _set_catalog_size(store, _MODEL_BYTES)
    cold = _selling_cold(store)
    needed = lab_pull_bytes_required(_MODEL_BYTES)
    _set_disk(store, cold.id, free=GIB, evictable=needed - GIB)
    loaded_id = uuid.uuid4()
    loaded = cold.model_copy(
        update={
            "id": loaded_id,
            "serial": "LOADED-GREEN",
            "loaded_catalog_id": CATALOG_LLAMA_8B,
            "loaded_instance_state": LoadedInstanceState.GREEN,
            "created_at": datetime.now(UTC) + timedelta(hours=1),
        }
    )
    store.devices_for(MARKETPLACE_TENANT_ID)[loaded.id] = loaded
    assert _ids(store) == [loaded_id, FYBER_AGX_DEVICE_ID]


def test_stale_draining_or_leased_host_is_not_listed():
    store = new_seeded_store()
    _set_catalog_size(store, _MODEL_BYTES)
    device = _selling_cold(store)
    needed = lab_pull_bytes_required(_MODEL_BYTES)
    _set_disk(store, device.id, free=needed, evictable=None)
    assert _ids(store) == [FYBER_AGX_DEVICE_ID]

    _selling_cold(store, last_heartbeat_at=datetime.now(UTC) - timedelta(seconds=1000))
    assert _ids(store) == []

    _selling_cold(store, owner_close_requested_at=datetime.now(UTC))
    assert _ids(store) == []

    device = _selling_cold(store, owner_close_requested_at=None)
    lease = Lease(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        kind=LeaseKind.P2_LOADED_MODEL,
        status=LeaseStatus.ACTIVE,
        renter_user_id=uuid.uuid4(),
        class_id=device.class_id,
        catalog_id=CATALOG_LLAMA_8B,
        device_id=device.id,
        reserved_hours=1,
        created_at=datetime.now(UTC),
    )
    store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = lease
    assert _ids(store) == []
    listed = list_renter_host_devices(
        store, MARKETPLACE_TENANT_ID, CATALOG_LLAMA_8B, include_leased=True
    )
    assert [row.id for row in listed] == [FYBER_AGX_DEVICE_ID]


def _offered_lease(store, device) -> Lease:
    lease = Lease(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        kind=LeaseKind.P2_LOADED_MODEL,
        status=LeaseStatus.OFFERED,
        renter_user_id=uuid.uuid4(),
        class_id=device.class_id,
        catalog_id=CATALOG_LLAMA_8B,
        device_id=device.id,
        host_org_id=device.host_org_id,
        reserved_hours=1,
        billing_record_id=uuid.uuid4(),
        created_at=datetime.now(UTC),
    )
    store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = lease
    return lease


async def test_cold_host_lease_start_dispatches_pull_and_load():
    store = new_seeded_store()
    _set_catalog_size(store, _MODEL_BYTES)
    device = _selling_cold(store)
    needed = lab_pull_bytes_required(_MODEL_BYTES)
    _set_disk(store, device.id, free=GIB, evictable=needed - GIB)
    lease = _offered_lease(store, device)
    result = await apply_payment_succeeded(
        store,
        PaymentSucceededPayload(
            tenant_id=MARKETPLACE_TENANT_ID,
            billing_record_id=lease.billing_record_id,
            amount_cents=1800,
        ),
    payment=settled_payment(lease),)
    assert result is not None
    assert result.status is LeaseStatus.STARTING
    starts = [
        job
        for job in store.jobs_for(MARKETPLACE_TENANT_ID).values()
        if job.kind is JobKind.LEASE_START and job.lease_id == lease.id
    ]
    assert len(starts) == 1
    start = starts[0]
    assert start.status is JobStatus.PENDING
    assert start.catalog_id == CATALOG_LLAMA_8B
    assert start.runtime == "nvidia"
    digest = store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B].image_ref
    assert digest
    assert start.image_ref == digest
    after = store.devices_for(MARKETPLACE_TENANT_ID)[device.id]
    assert after.loaded_catalog_id is None
    assert after.loaded_instance_state is LoadedInstanceState.NONE


async def test_unfit_cold_host_payment_does_not_start():
    store = new_seeded_store()
    _set_catalog_size(store, _MODEL_BYTES)
    device = _selling_cold(store)
    _set_disk(store, device.id, free=GIB, evictable=None)
    lease = _offered_lease(store, device)
    result = await apply_payment_succeeded(
        store,
        PaymentSucceededPayload(
            tenant_id=MARKETPLACE_TENANT_ID,
            billing_record_id=lease.billing_record_id,
            amount_cents=1800,
        ),
    payment=settled_payment(lease),)
    assert result is not None
    assert result.status is LeaseStatus.REFUNDED
    assert not any(
        job.kind is JobKind.LEASE_START
        for job in store.jobs_for(MARKETPLACE_TENANT_ID).values()
    )


async def test_unfit_cold_host_payment_is_refunded_before_marking_the_lease():
    from hypermesh_service.payment_client import FakePaymentClient

    store = new_seeded_store()
    _set_catalog_size(store, _MODEL_BYTES)
    device = _selling_cold(store)
    _set_disk(store, device.id, free=GIB, evictable=None)
    lease = _offered_lease(store, device)
    payment = FakePaymentClient()
    result = await apply_payment_succeeded(
        store,
        PaymentSucceededPayload(
            tenant_id=MARKETPLACE_TENANT_ID,
            billing_record_id=lease.billing_record_id,
            amount_cents=1800,
        ),
        settled_payment(lease, payment),
    )
    assert result is not None
    assert result.status is LeaseStatus.REFUNDED
    assert [row["billing_record_id"] for row in payment.uncharges] == [
        lease.billing_record_id
    ]
    assert payment.uncharges[0].get("failed_at") is not None
    assert result.gross_cents == 0


async def test_started_cold_host_payment_is_not_refunded():
    from hypermesh_service.payment_client import FakePaymentClient

    store = new_seeded_store()
    _set_catalog_size(store, _MODEL_BYTES)
    device = _selling_cold(store)
    needed = lab_pull_bytes_required(_MODEL_BYTES)
    _set_disk(store, device.id, free=GIB, evictable=needed - GIB)
    lease = _offered_lease(store, device)
    payment = FakePaymentClient()
    result = await apply_payment_succeeded(
        store,
        PaymentSucceededPayload(
            tenant_id=MARKETPLACE_TENANT_ID,
            billing_record_id=lease.billing_record_id,
            amount_cents=1800,
        ),
        settled_payment(lease, payment),
    )
    assert result is not None
    assert result.status is LeaseStatus.STARTING
    assert payment.uncharges == []


async def test_payment_does_not_resume_a_suspended_lease():
    store = new_seeded_store()
    _set_catalog_size(store, _MODEL_BYTES)
    device = _selling_cold(store)
    needed = lab_pull_bytes_required(_MODEL_BYTES)
    _set_disk(store, device.id, free=GIB, evictable=needed - GIB)
    lease = _offered_lease(store, device)
    suspended = lease.model_copy(update={"status": LeaseStatus.SUSPENDED})
    store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = suspended
    result = await apply_payment_succeeded(
        store,
        PaymentSucceededPayload(
            tenant_id=MARKETPLACE_TENANT_ID,
            billing_record_id=lease.billing_record_id,
            amount_cents=1800,
        ),
    payment=settled_payment(lease),)
    assert result is not None
    assert result.status is LeaseStatus.SUSPENDED
    assert not any(
        job.kind is JobKind.LEASE_START
        for job in store.jobs_for(MARKETPLACE_TENANT_ID).values()
    )


def test_payable_before_start_follows_the_cold_host_fit():
    from hypermesh_service.leases import lease_payable_before_start

    store = new_seeded_store()
    _set_catalog_size(store, _MODEL_BYTES)
    device = _selling_cold(store)
    needed = lab_pull_bytes_required(_MODEL_BYTES)
    _set_disk(store, device.id, free=GIB, evictable=needed - GIB)
    lease = _offered_lease(store, device)
    assert lease_payable_before_start(store, lease) is True

    _set_disk(store, device.id, free=GIB, evictable=None)
    assert lease_payable_before_start(store, lease) is False

    _set_disk(store, device.id, free=GIB, evictable=needed - GIB)
    suspended = lease.model_copy(update={"status": LeaseStatus.SUSPENDED})
    assert lease_payable_before_start(store, suspended) is False

    held = store.devices_for(MARKETPLACE_TENANT_ID)[device.id].model_copy(
        update={"owner_close_requested_at": datetime.now(UTC)}
    )
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = held
    assert lease_payable_before_start(store, lease) is False


def _delivery_request(store):
    from types import SimpleNamespace

    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(hm_store=store)))


def _delivery_evidence(lease, status: str = "offered"):
    from hypermesh_service.delivery_evidence import LeaseDeliveryEvidence

    return LeaseDeliveryEvidence(
        lease_id=lease.id,
        device_id=lease.device_id,
        loaded_catalog_id=None,
        loaded_instance_state="none",
        path_b_state="green",
        lease_status=status,
    )


def test_delivery_start_ready_answers_from_reloaded_placement_state():
    from hypermesh_service.billing_api import start_ready

    store = new_seeded_store()
    _set_catalog_size(store, _MODEL_BYTES)
    device = _selling_cold(store)
    needed = lab_pull_bytes_required(_MODEL_BYTES)
    _set_disk(store, device.id, free=GIB, evictable=needed - GIB)
    lease = _offered_lease(store, device)
    request = _delivery_request(store)
    assert start_ready(request, MARKETPLACE_TENANT_ID, _delivery_evidence(lease)) is True
    paid = lease.model_copy(update={"status": LeaseStatus.PAID})
    store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = paid
    assert start_ready(request, MARKETPLACE_TENANT_ID, _delivery_evidence(paid, "paid")) is True

    _set_disk(store, device.id, free=GIB, evictable=None)
    assert start_ready(request, MARKETPLACE_TENANT_ID, _delivery_evidence(lease)) is False


def test_delivery_start_ready_is_unknown_without_an_unstarted_lease_in_state():
    from hypermesh_service.billing_api import start_ready

    store = new_seeded_store()
    _set_catalog_size(store, _MODEL_BYTES)
    device = _selling_cold(store)
    lease = _offered_lease(store, device)
    request = _delivery_request(store)
    assert start_ready(request, MARKETPLACE_TENANT_ID, _delivery_evidence(lease, "active")) is None
    assert start_ready(_delivery_request(None), MARKETPLACE_TENANT_ID, _delivery_evidence(lease)) is None
    missing = lease.model_copy(update={"id": uuid.uuid4()})
    assert start_ready(request, MARKETPLACE_TENANT_ID, _delivery_evidence(missing)) is None


def test_payable_before_start_follows_the_post_payment_hold_gates():
    from hypermesh_service.domain.models import HostType
    from hypermesh_service.leases import lease_payable_before_start

    store = new_seeded_store()
    _set_catalog_size(store, _MODEL_BYTES)
    needed = lab_pull_bytes_required(_MODEL_BYTES)
    device = _selling_cold(store)
    _set_disk(store, device.id, free=GIB, evictable=needed - GIB)
    lease = _offered_lease(store, device)
    assert lease_payable_before_start(store, lease) is True

    _selling_cold(store, last_heartbeat_at=datetime.now(UTC) - timedelta(days=1))
    assert lease_payable_before_start(store, lease) is False

    _selling_cold(store, host_type=HostType.SUPERVISOR)
    assert lease_payable_before_start(store, lease) is False


async def test_payment_for_a_lease_suspended_before_start_is_refunded():
    from hypermesh_service.payment_client import FakePaymentClient

    store = new_seeded_store()
    _set_catalog_size(store, _MODEL_BYTES)
    device = _selling_cold(store)
    lease = _offered_lease(store, device)
    store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = lease.model_copy(
        update={"status": LeaseStatus.SUSPENDED}
    )
    payment = FakePaymentClient()
    result = await apply_payment_succeeded(
        store,
        PaymentSucceededPayload(
            tenant_id=MARKETPLACE_TENANT_ID,
            billing_record_id=lease.billing_record_id,
            amount_cents=1800,
        ),
        settled_payment(lease, payment),
    )
    assert result is not None
    assert result.status is LeaseStatus.SUSPENDED
    assert [row["billing_record_id"] for row in payment.uncharges] == [
        lease.billing_record_id
    ]
    assert result.gross_cents == 0
    assert store.leases_for(MARKETPLACE_TENANT_ID)[lease.id].gross_cents == 0


async def test_replayed_payment_for_a_lease_suspended_after_start_is_not_refunded():
    from hypermesh_service.payment_client import FakePaymentClient

    store = new_seeded_store()
    _set_catalog_size(store, _MODEL_BYTES)
    device = _selling_cold(store)
    lease = _offered_lease(store, device)
    store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = lease.model_copy(
        update={"status": LeaseStatus.SUSPENDED, "activated_at": datetime.now(UTC)}
    )
    payment = FakePaymentClient()
    result = await apply_payment_succeeded(
        store,
        PaymentSucceededPayload(
            tenant_id=MARKETPLACE_TENANT_ID,
            billing_record_id=lease.billing_record_id,
            amount_cents=1800,
        ),
        settled_payment(lease, payment),
    )
    assert result is not None
    assert result.status is LeaseStatus.SUSPENDED
    assert payment.uncharges == []


def _fitting_cold_host(store):
    _set_catalog_size(store, _MODEL_BYTES)
    device = _selling_cold(store)
    needed = lab_pull_bytes_required(_MODEL_BYTES)
    _set_disk(store, device.id, free=GIB, evictable=needed - GIB)
    return device


async def _pay(store, lease, payment=None):
    return await apply_payment_succeeded(
        store,
        PaymentSucceededPayload(
            tenant_id=MARKETPLACE_TENANT_ID,
            billing_record_id=lease.billing_record_id,
            amount_cents=1800,
        ),
        settled_payment(lease, payment),
    )


async def test_second_offer_on_a_host_is_not_payable_after_the_first_pays():
    from hypermesh_service.leases import lease_payable_before_start
    from hypermesh_service.billing_api import start_ready

    store = new_seeded_store()
    device = _fitting_cold_host(store)
    first = _offered_lease(store, device)
    second = _offered_lease(store, device)
    assert lease_payable_before_start(store, first) is True
    assert lease_payable_before_start(store, second) is True

    started = await _pay(store, first)
    assert started is not None and started.status is LeaseStatus.STARTING

    second = store.leases_for(MARKETPLACE_TENANT_ID)[second.id]
    assert lease_payable_before_start(store, second) is False
    # The provider delivery read reports the same answer.
    request = _delivery_request(store)
    assert start_ready(request, MARKETPLACE_TENANT_ID, _delivery_evidence(second)) is False


async def test_second_payment_on_a_held_host_is_refunded_and_not_started():
    from hypermesh_service.payment_client import FakePaymentClient

    store = new_seeded_store()
    device = _fitting_cold_host(store)
    first = _offered_lease(store, device)
    second = _offered_lease(store, device)
    await _pay(store, first)

    payment = FakePaymentClient()
    result = await _pay(store, second, payment)
    assert result is not None
    assert result.status is LeaseStatus.REFUNDED
    assert result.gross_cents == 0
    assert [row["billing_record_id"] for row in payment.uncharges] == [second.billing_record_id]
    assert store.leases_for(MARKETPLACE_TENANT_ID)[first.id].status is LeaseStatus.STARTING
    starts = [
        job
        for job in store.jobs_for(MARKETPLACE_TENANT_ID).values()
        if job.kind is JobKind.LEASE_START
    ]
    assert [job.lease_id for job in starts] == [first.id]


async def test_single_cold_lease_is_payable_and_starts_without_refund():
    from hypermesh_service.leases import lease_payable_before_start
    from hypermesh_service.payment_client import FakePaymentClient

    store = new_seeded_store()
    device = _fitting_cold_host(store)
    lease = _offered_lease(store, device)
    assert lease_payable_before_start(store, lease) is True
    payment = FakePaymentClient()
    result = await _pay(store, lease, payment)
    assert result is not None and result.status is LeaseStatus.STARTING
    assert payment.uncharges == []


async def test_payment_sees_a_sibling_lease_paid_on_another_replica():
    from hypermesh_service.payment_client import FakePaymentClient

    store = new_seeded_store()
    device = _fitting_cold_host(store)
    first = _offered_lease(store, device)
    second = _offered_lease(store, device)
    await _pay(store, first)
    # This replica's memory still shows the sibling as offered; persist does not.
    store.leases[MARKETPLACE_TENANT_ID][first.id] = first

    payment = FakePaymentClient()
    result = await _pay(store, second, payment)
    assert result is not None
    assert result.status is LeaseStatus.REFUNDED
    assert [row["billing_record_id"] for row in payment.uncharges] == [second.billing_record_id]
    assert store.leases_for(MARKETPLACE_TENANT_ID)[first.id].status is LeaseStatus.STARTING


def test_private_choice_only_allows_bound_self_use():
    store = new_seeded_store()
    _mark_store(store)
    tenant = MARKETPLACE_TENANT_ID
    device = store.devices_for(tenant)[FYBER_AGX_DEVICE_ID]
    args = store, tenant, CATALOG_LLAMA_8B
    store._persist.host_privacy(tenant, device.id, device.host_org_id, True)
    assert not list_renter_host_devices(*args)
    assert not list_renter_host_devices(*args, private_owner_device=uuid.uuid4())
    assert [d.id for d in list_renter_host_devices(*args, private_owner_device=device.id)] == [device.id]
    _mark_store(store, sell_state=SellState.PAUSED)
    assert not list_renter_host_devices(*args, private_owner_device=device.id)
    _mark_store(store)
    assert not list_renter_host_devices(*args)
    store._persist.host_privacy(tenant, device.id, device.host_org_id, False)
    assert [d.id for d in list_renter_host_devices(*args)] == [device.id]


def test_default_selling_waits_for_certification_and_preserves_privacy():
    from hypermesh_service.default_selling import resume_on_poll
    store = new_seeded_store()
    tenant = MARKETPLACE_TENANT_ID
    _mark_store(store, sell_state=SellState.NA)
    device = store.devices_for(tenant)[FYBER_AGX_DEVICE_ID]
    now = datetime.now(UTC)
    device = device.model_copy(update={"last_path_b_at": now, "last_heartbeat_at": now,
                                       "path_b_state": PathBState.UNCERTIFIED})
    store.devices_for(tenant)[device.id] = device
    assert resume_on_poll(store, device, None) is None
    device = device.model_copy(update={"path_b_state": PathBState.GREEN})
    store.devices_for(tenant)[device.id] = device
    store._persist.host_privacy(tenant, device.id, device.host_org_id, True)
    assert resume_on_poll(store, device, None) is None
    store._persist.host_privacy(tenant, device.id, device.host_org_id, False)
    resume = resume_on_poll(store, device, None)
    assert resume.kind == JobKind.SELL_PAUSE and resume.until <= datetime.now(UTC)
    assert store.devices_for(tenant)[device.id].sell_state == SellState.NA
    store._persist.set_selling_hold(tenant, device.id, "admin", True)
    assert resume_on_poll(store, device, resume) is None
