from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID, FYBER_AGX_SERIAL
"""Certified host-to-model pairs. Additive renter fields. Checkout gate unchanged."""


import uuid
from datetime import UTC, datetime

import pytest

from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME
from hypermesh_service.certified_pairs import (
    certified_catalog_ids_by_device,
    certified_hosts_by_catalog,
)
from hypermesh_service.domain.models import (
    PathBState,
    ScorecardRecord,
    SellState,
)
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.store import new_seeded_store
from conftest import DEFAULT_RENTER_SUB


PIN = SEEDED_LLAMA_RUNTIME
LEAK_SERIAL = "SERIAL-SHOULD-NOT-LEAK"
LEAK_RATE = 4242.5
T_OLD = datetime(2026, 1, 1, tzinfo=UTC)
T_NEW = datetime(2026, 1, 2, tzinfo=UTC)
_FORBIDDEN_KEYS = {
    "serial",
    "tokens_per_sec",
    "decode_tok_s",
    "thermal_c",
    "sample_ms",
    "power_w",
}


def _assert_no_rate_or_serial(node: object) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            assert key not in _FORBIDDEN_KEYS, key
            _assert_no_rate_or_serial(value)
    elif isinstance(node, list):
        for item in node:
            _assert_no_rate_or_serial(item)


def _device(store):
    return store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]


def _update_device(store, **fields: object) -> None:
    device = _device(store)
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device.model_copy(update=fields)


def _update_catalog(store, catalog_id: str = CATALOG_LLAMA_8B, **fields: object) -> None:
    entry = store.catalog_for(MARKETPLACE_TENANT_ID)[catalog_id]
    store.catalog_for(MARKETPLACE_TENANT_ID)[entry.id] = entry.model_copy(update=fields)


def _add_scorecard(
    store,
    *,
    sustained: bool,
    recorded_at: datetime = T_NEW,
    catalog_id: str = CATALOG_LLAMA_8B,
    class_id: str = "agx-large",
    device_id: uuid.UUID = FYBER_AGX_DEVICE_ID,
) -> ScorecardRecord:
    row = ScorecardRecord(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        device_id=device_id,
        catalog_id=catalog_id,
        class_id=class_id,
        serial=LEAK_SERIAL,
        image_hash="sha256:host",
        runtime="nvidia",
        prompt_pack="pack-v1",
        sample_ms=800,
        decode_tok_s=LEAK_RATE,
        sustained=sustained,
        thermal_c=88.8,
        recorded_at=recorded_at,
    )
    store.scorecards_for(MARKETPLACE_TENANT_ID)[row.id] = row
    return row


def _arm(
    store,
    *,
    path_b: PathBState = PathBState.GREEN,
    certified: bool = True,
    sustained: bool = True,
    recorded_at: datetime = T_NEW,
    class_id: str = "agx-large",
    selling: bool = True,
) -> None:
    _update_device(
        store,
        path_b_state=path_b,
        sell_state=SellState.SELLING if selling else SellState.PAUSED,
        last_heartbeat_at=datetime.now(UTC),
        enrolled=True,
    )
    _update_catalog(
        store,
        certified=certified,
        image_ref=PIN,
        tokens_per_sec=12.5,
        class_id="agx-large",
    )
    _add_scorecard(
        store,
        sustained=sustained,
        recorded_at=recorded_at,
        class_id=class_id,
    )


def _renter_body(**extra: object) -> dict[str, object]:
    body: dict[str, object] = {"request_id": str(uuid.uuid4()),
        "kind": "p2_loaded_model",
        "catalog_id": CATALOG_LLAMA_8B,
        "renter_user_id": DEFAULT_RENTER_SUB,
        "purpose": "renter",
        "device_id": str(FYBER_AGX_DEVICE_ID),
    }
    body.update(extra)
    return body


def test_pair_appears_only_when_device_catalog_and_latest_scorecard_hold():
    store = new_seeded_store()
    _arm(store)
    assert certified_catalog_ids_by_device(store, MARKETPLACE_TENANT_ID) == {
        FYBER_AGX_DEVICE_ID: [CATALOG_LLAMA_8B]
    }
    hosts = certified_hosts_by_catalog(store, MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    assert [row.device_id for row in hosts] == [FYBER_AGX_DEVICE_ID]
    assert hosts[0].public_label == f"agx-large {str(FYBER_AGX_DEVICE_ID)[:8]}"
    assert not hasattr(hosts[0], "serial") or "serial" not in hosts[0].model_dump()


def test_uncertified_device_drops_the_pair():
    store = new_seeded_store()
    _arm(store, path_b=PathBState.SUSPENDED)
    assert certified_catalog_ids_by_device(store, MARKETPLACE_TENANT_ID) == {}
    assert certified_hosts_by_catalog(store, MARKETPLACE_TENANT_ID) == {}


def test_uncertified_catalog_drops_the_pair():
    store = new_seeded_store()
    _arm(store, certified=False)
    assert certified_catalog_ids_by_device(store, MARKETPLACE_TENANT_ID) == {}
    assert certified_hosts_by_catalog(store, MARKETPLACE_TENANT_ID) == {}


def test_latest_scorecard_not_sustained_drops_the_pair():
    store = new_seeded_store()
    _arm(store, sustained=False)
    assert certified_catalog_ids_by_device(store, MARKETPLACE_TENANT_ID) == {}
    assert certified_hosts_by_catalog(store, MARKETPLACE_TENANT_ID) == {}


def test_newer_unsustained_scorecard_drops_an_older_pass():
    store = new_seeded_store()
    _arm(store, sustained=True, recorded_at=T_OLD)
    _add_scorecard(store, sustained=False, recorded_at=T_NEW)
    assert certified_catalog_ids_by_device(store, MARKETPLACE_TENANT_ID) == {}


def test_newer_sustained_scorecard_keeps_the_pair():
    store = new_seeded_store()
    _arm(store, sustained=False, recorded_at=T_OLD)
    _add_scorecard(store, sustained=True, recorded_at=T_NEW)
    assert certified_catalog_ids_by_device(store, MARKETPLACE_TENANT_ID) == {
        FYBER_AGX_DEVICE_ID: [CATALOG_LLAMA_8B]
    }


def test_different_class_id_does_not_pair():
    store = new_seeded_store()
    _arm(store, class_id="thor")
    assert certified_catalog_ids_by_device(store, MARKETPLACE_TENANT_ID) == {}

    cards = store.scorecards_for(MARKETPLACE_TENANT_ID)
    for key in list(cards.keys()):
        del cards[key]
    _update_catalog(store, class_id="nx-volume")
    _add_scorecard(store, sustained=True, recorded_at=T_NEW, class_id="agx-large")
    assert _device(store).class_id == "agx-large"
    assert store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B].class_id == "nx-volume"
    assert certified_catalog_ids_by_device(store, MARKETPLACE_TENANT_ID) == {}


@pytest.mark.asyncio
async def test_renter_views_list_the_pair_without_serial_or_rates(
    http_client, tenant_headers, app
):
    _arm(app.state.hm_store)
    hosts = await http_client.get("/api/v1/hypermesh/renter/hosts", headers=tenant_headers)
    assert hosts.status_code == 200, hosts.text
    row = next(item for item in hosts.json() if item["device_id"] == str(FYBER_AGX_DEVICE_ID))
    assert row["certified_catalog_ids"] == [CATALOG_LLAMA_8B]
    _assert_no_rate_or_serial(hosts.json())
    assert LEAK_SERIAL not in hosts.text
    assert FYBER_AGX_SERIAL not in hosts.text
    assert "4242.5" not in hosts.text

    catalog = await http_client.get(
        "/api/v1/hypermesh/renter/catalog", headers=tenant_headers
    )
    assert catalog.status_code == 200, catalog.text
    card = next(item for item in catalog.json() if item["id"] == CATALOG_LLAMA_8B)
    assert card["certified_hosts"] == [
        {
            "device_id": str(FYBER_AGX_DEVICE_ID),
            "public_label": f"agx-large {str(FYBER_AGX_DEVICE_ID)[:8]}",
        }
    ]
    assert set(card["certified_hosts"][0]) == {"device_id", "public_label"}
    _assert_no_rate_or_serial(catalog.json())
    assert LEAK_SERIAL not in catalog.text
    assert "4242.5" not in catalog.text
    assert "tokens_per_sec" not in catalog.text

    public = await http_client.get("/api/v1/hypermesh/catalog")
    assert public.status_code == 200, public.text
    public_card = next(item for item in public.json() if item["id"] == CATALOG_LLAMA_8B)
    assert "certified_hosts" not in public_card
    assert "device_id" not in public_card
    assert str(FYBER_AGX_DEVICE_ID) not in public.text
    assert LEAK_SERIAL not in public.text

    portal = await http_client.get(
        "/api/v1/hypermesh/devices",
        headers=tenant_headers,
        params={"view": "portal"},
    )
    desk = next(item for item in portal.json() if item["id"] == str(FYBER_AGX_DEVICE_ID))
    assert desk["certified_catalog_ids"] == [CATALOG_LLAMA_8B]
    assert "decode_tok_s" not in desk


@pytest.mark.asyncio
async def test_empty_pairs_leave_hosts_and_catalog_in_place(
    http_client, tenant_headers, app
):
    _update_device(
        app.state.hm_store,
        sell_state=SellState.SELLING,
        last_heartbeat_at=datetime.now(UTC),
        enrolled=True,
    )
    hosts = await http_client.get("/api/v1/hypermesh/renter/hosts", headers=tenant_headers)
    assert hosts.status_code == 200, hosts.text
    assert len(hosts.json()) == 1
    assert hosts.json()[0]["certified_catalog_ids"] == []
    catalog = await http_client.get(
        "/api/v1/hypermesh/renter/catalog", headers=tenant_headers
    )
    assert catalog.status_code == 200, catalog.text
    assert any(row["id"] == CATALOG_LLAMA_8B for row in catalog.json())
    assert all(row["certified_hosts"] == [] for row in catalog.json())


@pytest.mark.asyncio
async def test_checkout_gate_does_not_require_a_certified_pair(
    http_client, tenant_headers, app, payment_client
):
    """Today's lease bind stays the selling certified host. A pair is not required."""

    _arm(app.state.hm_store, sustained=False)
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_renter_body(),
    )
    assert created.status_code == 201, created.text
    assert created.json()["device_id"] == str(FYBER_AGX_DEVICE_ID)
    assert created.json()["catalog_id"] == CATALOG_LLAMA_8B
    assert payment_client.calls
    hosts = await http_client.get(
        "/api/v1/hypermesh/renter/hosts",
        headers=tenant_headers,
        params={"catalog_id": CATALOG_LLAMA_8B},
    )
    assert hosts.status_code == 200
    assert hosts.json()[0]["certified_catalog_ids"] == []
