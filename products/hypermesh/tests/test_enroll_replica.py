from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID
"""Mint on one store view must enroll on another that shares persist."""


import uuid

import pytest

from api.core import config as api_config
from hypermesh_service.domain.models import (
    hash_enroll_token,
    new_enroll_token,
    token_matches,
    token_prefix,
)
from hypermesh_service.payment_client import FakePaymentClient
from hypermesh_service.persist import MemoryPersistSession, resolve_persist
from hypermesh_service.seed import (MARKETPLACE_TENANT_ID)
from hypermesh_service.store import HypermeshStore, new_seeded_store
from conftest import tenant_session_headers


def _mint_enroll_token(store: HypermeshStore, device_id: uuid.UUID) -> str:
    device = store.devices_for(MARKETPLACE_TENANT_ID)[device_id]
    raw = new_enroll_token()
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device.model_copy(
        update={
            "enroll_token_hash": hash_enroll_token(raw),
            "enroll_token_prefix": token_prefix(raw),
        }
    )
    return raw


def _consume_enroll_token(store: HypermeshStore, device: object) -> None:
    enrolled = device.model_copy(
        update={
            "enrolled": True,
            "enroll_token_used_hash": device.enroll_token_hash,
            "enroll_token_hash": None,
        }
    )
    store.devices_for(MARKETPLACE_TENANT_ID)[enrolled.id] = enrolled


def test_enroll_token_minted_on_one_store_is_visible_on_sibling_store():
    session = MemoryPersistSession()
    minter = new_seeded_store(session)
    enrollee = HypermeshStore(session)
    raw = _mint_enroll_token(minter, FYBER_AGX_DEVICE_ID)

    stale = enrollee.devices[MARKETPLACE_TENANT_ID][FYBER_AGX_DEVICE_ID]
    assert not (
        stale.enroll_token_hash and token_matches(raw, stale.enroll_token_hash)
    )

    matched, used = enrollee.device_by_enroll_token(MARKETPLACE_TENANT_ID, raw)
    assert used is None
    assert matched is not None
    assert matched.id == FYBER_AGX_DEVICE_ID
    assert token_matches(raw, matched.enroll_token_hash or "")

    _consume_enroll_token(enrollee, matched)

    reuse_matched, reuse_used = minter.device_by_enroll_token(MARKETPLACE_TENANT_ID, raw)
    assert reuse_matched is None
    assert reuse_used is not None
    assert reuse_used.id == FYBER_AGX_DEVICE_ID


def test_unknown_enroll_token_stays_invalid_on_sibling_store():
    session = MemoryPersistSession()
    new_seeded_store(session)
    enrollee = HypermeshStore(session)
    matched, used = enrollee.device_by_enroll_token(
        MARKETPLACE_TENANT_ID, "not-a-real-enroll-token"
    )
    assert matched is None
    assert used is None


def test_resolve_persist_dummy_or_missing_url_is_memory(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://x:x@localhost:1/x")
    assert isinstance(resolve_persist(True), MemoryPersistSession)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert isinstance(resolve_persist(True, ""), MemoryPersistSession)
    assert isinstance(resolve_persist(False, "postgresql://real:real@db/controlplane"), MemoryPersistSession)


def _patch_service_settings(monkeypatch) -> None:
    monkeypatch.setattr(
        api_config.settings,
        "database_url",
        "postgresql+asyncpg://x:x@localhost:1/x",
    )
    monkeypatch.delenv("HYPERMESH_PAYMENT_PROVIDER_URL", raising=False)
    monkeypatch.setattr(api_config.settings, "service_name", "hypermesh-service-test")


@pytest.mark.asyncio
async def test_http_mint_on_replica_a_enroll_on_replica_b(monkeypatch):
    from asgi_lifespan import LifespanManager
    import httpx

    from hypermesh_service.app import create_app

    _patch_service_settings(monkeypatch)
    persist = MemoryPersistSession()
    headers = {"X-Tenant-ID": str(MARKETPLACE_TENANT_ID)}
    mint_headers = tenant_session_headers(MARKETPLACE_TENANT_ID)

    def _app():
        return create_app(
            test_event_sink=[],
            enable_db_middleware=False,
            payment_client=FakePaymentClient(),
            persist_session=persist,
        )

    app_a = _app()
    app_b = _app()
    async with LifespanManager(app_a), LifespanManager(app_b):
        transport_a = httpx.ASGITransport(app=app_a)
        transport_b = httpx.ASGITransport(app=app_b)
        async with (
            httpx.AsyncClient(transport=transport_a, base_url="http://replica-a") as client_a,
            httpx.AsyncClient(transport=transport_b, base_url="http://replica-b") as client_b,
        ):
            issued = await client_a.post(
                f"/api/v1/hypermesh/devices/{FYBER_AGX_DEVICE_ID}/enroll-token",
                headers=mint_headers,
            )
            assert issued.status_code == 200, issued.text
            raw = issued.json()["enroll_token"]
            assert raw

            enrolled = await client_b.post(
                "/api/v1/hypermesh/agent/enroll",
                headers=headers,
                json={"enroll_token": raw, "image_hash": "img-replica"},
            )
            assert enrolled.status_code == 200, enrolled.text
            assert enrolled.json()["device_id"] == str(FYBER_AGX_DEVICE_ID)
            secret = enrolled.json()["device_secret"]
            assert secret.startswith("hm_dev_")
            assert "Authorization" not in enrolled.request.headers

            reuse = await client_a.post(
                "/api/v1/hypermesh/agent/enroll",
                headers=headers,
                json={"enroll_token": raw},
            )
            assert reuse.status_code == 409, reuse.text
            assert reuse.json()["detail"] == "Enroll token already used"

            bogus = await client_b.post(
                "/api/v1/hypermesh/agent/enroll",
                headers=headers,
                json={"enroll_token": "bogus-enroll-token-value"},
            )
            assert bogus.status_code == 401, bogus.text
            assert bogus.json()["detail"] == "Invalid enroll token"
