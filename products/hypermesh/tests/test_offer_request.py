"""A lost offer response can be retried without creating another checkout."""
import uuid
from unittest.mock import AsyncMock, Mock

import pytest
from conftest import CATALOG_LLAMA_8B, DEFAULT_RENTER_SUB


@pytest.mark.asyncio
async def test_offer_request_replays_same_checkout_and_rejects_changed_body(http_client, app, tenant_headers, monkeypatch):
    payment = app.state.payment_client
    original = payment.create_lease_payment
    create = AsyncMock(side_effect=original)
    monkeypatch.setattr(payment, "create_lease_payment", create)
    body = {"request_id": str(uuid.uuid4()), "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B, "renter_user_id": DEFAULT_RENTER_SUB, "reserved_hours": 1}
    first = await http_client.post("/api/v1/hypermesh/leases", headers=tenant_headers, json=body)
    assert first.status_code == 201, first.text
    replay = await http_client.post("/api/v1/hypermesh/leases", headers=tenant_headers, json=body)
    assert replay.status_code == 201 and replay.json()["id"] == first.json()["id"]
    assert create.await_count == 1
    conflict = await http_client.post("/api/v1/hypermesh/leases", headers=tenant_headers, json=body | {"reserved_hours": 2})
    assert conflict.status_code == 409
    assert create.await_count == 1


@pytest.mark.asyncio
async def test_paid_usd_offer_keeps_buyer_use_on_retry(http_client, app, tenant_headers, monkeypatch):
    from hypermesh_service.payment_client import FakePaymentClient

    payment = FakePaymentClient(currency="usd", actor_sub=DEFAULT_RENTER_SUB)
    monkeypatch.setattr(app.state, "payment_client", payment)
    create = AsyncMock(side_effect=payment.create_lease_payment)
    monkeypatch.setattr(payment, "create_lease_payment", create)
    body = {
        "request_id": str(uuid.uuid4()),
        "kind": "p2_loaded_model",
        "catalog_id": CATALOG_LLAMA_8B,
        "renter_user_id": DEFAULT_RENTER_SUB,
        "buyer_use": "business",
    }
    url = "/api/v1/hypermesh/leases"
    first = await http_client.post(url, headers=tenant_headers, json=body)
    assert first.status_code == 201, first.text
    replay = await http_client.post(url, headers=tenant_headers, json=body)
    assert replay.status_code == 201
    conflict = await http_client.post(url, headers=tenant_headers, json=body | {"buyer_use": "personal"})
    assert conflict.status_code == 409
    create.assert_awaited_once()
    assert create.await_args.kwargs["metadata"]["buyer_use"] == "business"


@pytest.mark.asyncio
async def test_slow_offer_calls_renew_claim_and_lost_claim_cancels_work(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from fastapi import HTTPException
    from hypermesh_service import leases
    monkeypatch.setattr(leases, "PROVISIONAL_CLAIM_SECONDS", 0.04)
    calls = []
    def renew(*args):
        calls.append(args)
        return True
    claim = SimpleNamespace(tenant_id=uuid.uuid4(), id=uuid.uuid4(), created_at=__import__("datetime").datetime.now(__import__("datetime").UTC))
    store = SimpleNamespace(_persist=SimpleNamespace(renew_provisional_claim=renew))
    async with leases.provisional_claim_renewal(store, claim):
        await asyncio.sleep(0.08)
    assert len(calls) >= 3
    store._persist.renew_provisional_claim = lambda *args: False
    with pytest.raises(HTTPException) as error:
        async with leases.provisional_claim_renewal(store, claim):
            await asyncio.sleep(1)
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_private_result_retries_share_one_slot_and_release_it():
    from fastapi import HTTPException
    from hypermesh_service.private_models.renter import private_result_slot
    from hypermesh_service.store import HypermeshStore
    tenant, device = uuid.uuid4(), uuid.uuid4()
    store = HypermeshStore()
    async with private_result_slot(store, tenant, device):
        with pytest.raises(HTTPException) as error:
            async with private_result_slot(store, tenant, device):
                raise AssertionError("duplicate entered")
        assert error.value.status_code == 429
    async with private_result_slot(store, tenant, device):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_point", ["payment_response", "contract"])
async def test_lost_payment_reply_and_contract_failure_retry_one_payment(http_client, app, tenant_headers, monkeypatch, failure_point):
    payment = app.state.payment_client
    original = payment.create_lease_payment
    lost = True
    async def create(**kwargs):
        nonlocal lost
        result = await original(**kwargs)
        if lost and failure_point == "payment_response":
            lost = False
            raise RuntimeError("response lost after payment commit")
        return result
    monkeypatch.setattr(payment, "create_lease_payment", create)
    contract = app.state.contract_client
    fulfill = contract.fulfill
    async def failing_contract(**kwargs):
        nonlocal lost
        if lost and failure_point == "contract":
            lost = False
            raise RuntimeError("contract unavailable")
        return await fulfill(**kwargs)
    monkeypatch.setattr(contract, "fulfill", failing_contract)
    body = {"request_id": str(uuid.uuid4()), "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B, "renter_user_id": DEFAULT_RENTER_SUB, "reserved_hours": 1}
    failed = await http_client.post("/api/v1/hypermesh/leases", headers=tenant_headers, json=body)
    assert failed.status_code >= 500
    response = await http_client.post("/api/v1/hypermesh/leases", headers=tenant_headers, json=body)
    assert response.status_code == 201, response.text
    assert len(payment.calls) == 1
    assert len(payment._offer_results) == 1


@pytest.mark.asyncio
async def test_matching_expired_offer_request_can_recover(http_client, app, tenant_headers, tenant_a):
    from datetime import UTC, datetime, timedelta

    store = app.state.hm_store
    body = {"request_id": str(uuid.uuid4()), "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B, "renter_user_id": DEFAULT_RENTER_SUB, "reserved_hours": 1}
    created = await http_client.post("/api/v1/hypermesh/leases", headers=tenant_headers, json=body)
    assert created.status_code == 201
    lease_id = uuid.UUID(created.json()["id"])
    previous = store.leases_for(tenant_a)[lease_id]
    stale = previous.model_copy(update={"billing_record_id": None, "created_at": datetime.now(UTC) - timedelta(minutes=3)})
    store.leases_for(tenant_a)[lease_id] = stale
    result = await http_client.post("/api/v1/hypermesh/leases", headers=tenant_headers, json=body)
    assert result.status_code == 201 and result.json()["id"] == str(lease_id)
    assert result.json()["billing_record_id"] == str(previous.billing_record_id)
    assert len(app.state.payment_client.calls) == 1


@pytest.mark.asyncio
async def test_operations_only_private_results_acquire_distributed_slot(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from hypermesh_service.persist import SqlPersistSession
    from hypermesh_service.private_models import poll_claim, renter
    monkeypatch.setenv("HYPERMESH_MODEL_OPERATIONS_ENABLED", "1")
    monkeypatch.setenv("HYPERMESH_MODEL_LAB_ENABLED", "0")
    monkeypatch.setenv("HYPERMESH_MODEL_RENTER_ENABLED", "0")
    acquire = AsyncMock(return_value=True)
    release = AsyncMock()
    monkeypatch.setattr(poll_claim, "acquire", acquire)
    monkeypatch.setattr(poll_claim, "live", AsyncMock(return_value=True))
    monkeypatch.setattr(poll_claim, "release", release)
    store = SimpleNamespace(_persist=object.__new__(SqlPersistSession))
    async with renter.private_result_slot(store, uuid.uuid4(), uuid.uuid4()):
        pass
    acquire.assert_awaited_once()
    release.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["lease_start", "lease_stop"])
async def test_waiting_private_result_reloads_completed_job_and_retries_side_effect(monkeypatch, kind):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from hypermesh_service.domain.models import JobKind, JobStatus
    from hypermesh_service.interfaces.api import routes
    from hypermesh_service.private_models import renter, validation
    from hypermesh_service import leases
    from hypermesh_service.domain.models import JobResultBody

    tenant, identifier, device, lease = [uuid.uuid4() for _ in range(4)]
    pending = SimpleNamespace(id=identifier, device_id=device, lease_id=lease,
        source_ref="hmblob:test", status=JobStatus.PENDING, kind=JobKind(kind), image_hash="a" * 64)
    completed = SimpleNamespace(**vars(pending) | {"status": JobStatus.PASSED})
    store = SimpleNamespace(jobs={}, jobs_for=lambda _: {identifier: pending})
    reads = AsyncMock(side_effect=[pending, completed])
    monkeypatch.setenv("HYPERMESH_MODEL_OPERATIONS_ENABLED", "1")
    monkeypatch.setattr(validation, "lab_result", AsyncMock(return_value=None))
    monkeypatch.setattr(renter, "result_job", reads)
    monkeypatch.setattr(routes, "_store", lambda _: store)
    monkeypatch.setattr(routes, "require_tenant_id", lambda _: tenant)
    monkeypatch.setattr(routes, "_require_device_auth", AsyncMock())
    monkeypatch.setattr(routes, "_payment", lambda _: None)
    @asynccontextmanager
    async def slot(*args):
        yield
    monkeypatch.setattr(renter, "private_result_slot", slot)
    activate, settle = AsyncMock(), AsyncMock()
    monkeypatch.setattr(routes, "maybe_activate_lease", activate)
    monkeypatch.setattr(leases, "replay_private_stop_settlement", settle)
    result = await routes.agent_job_result(SimpleNamespace(), identifier,
        JobResultBody(passed=True, image_hash="a" * 64))
    assert result is completed and reads.await_count == 2
    assert (activate if kind == "lease_start" else settle).await_count == 1



@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [False, True])
async def test_failed_creator_keeps_retry_claim_or_committed_offer(http_client, app, tenant_headers, tenant_a, monkeypatch, committed):
    from datetime import datetime, timedelta
    store = app.state.hm_store
    replacement = None
    async def lost_creator(**kwargs):
        nonlocal replacement
        identifier = uuid.UUID(kwargs["metadata"]["lease_id"])
        original = store.leases_for(tenant_a)[identifier]
        replacement = original.model_copy(update={
            "created_at": original.created_at + timedelta(seconds=1),
            "billing_record_id": uuid.uuid4() if committed else None,
        })
        store.leases_for(tenant_a)[identifier] = replacement
        raise RuntimeError("original creator lost its claim")
    monkeypatch.setattr(app.state.payment_client, "create_lease_payment", lost_creator)
    body = {"request_id": str(uuid.uuid4()), "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B, "renter_user_id": DEFAULT_RENTER_SUB, "reserved_hours": 1}
    result = await http_client.post("/api/v1/hypermesh/leases", headers=tenant_headers, json=body)
    assert result.status_code >= 500
    assert replacement is not None
    assert datetime.fromisoformat(store._persist.rows["leases"][str(tenant_a)][str(replacement.id)]["created_at"]) == replacement.created_at
    assert store.leases_for(tenant_a)[replacement.id].billing_record_id == replacement.billing_record_id


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_default", [False, True])
async def test_legacy_offer_hash_recovers_checkout(http_client, app, tenant_headers, tenant_a, explicit_default):
    from hypermesh_service.domain.models import LeaseCreate
    from hypermesh_service.private_models.admission_contracts import canonical_hash

    body = {"request_id": str(uuid.uuid4()), "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B, "renter_user_id": DEFAULT_RENTER_SUB, "reserved_hours": 1}
    created = await http_client.post("/api/v1/hypermesh/leases", headers=tenant_headers, json=body)
    assert created.status_code == 201, created.text
    lease_id = uuid.UUID(created.json()["id"])
    store = app.state.hm_store
    lease = store.leases_for(tenant_a)[lease_id]
    # Reconstruct the persisted pre-contract_meters representation independently.
    legacy_payload = LeaseCreate.model_validate(body).model_dump(
        mode="json", exclude={"contract_meters", "self_use", "buyer_use"}
    )
    legacy_payload["renter_user_id"] = str(lease.renter_user_id)
    store.leases_for(tenant_a)[lease_id] = lease.model_copy(update={"offer_request_sha256": canonical_hash(legacy_payload)})
    store.reload_billing_state(tenant_a)
    retry = body | ({"contract_meters": ["wall_time", "capacity_block"]} if explicit_default else {})
    replay = await http_client.post("/api/v1/hypermesh/leases", headers=tenant_headers, json=retry)
    assert replay.status_code == 201, replay.text
    assert replay.json()["id"] == str(lease_id)
    assert replay.json()["billing_record_id"] == str(lease.billing_record_id)
    conflict = await http_client.post("/api/v1/hypermesh/leases", headers=tenant_headers,
                                     json=body | {"contract_meters": ["token_digest_count"]})
    assert conflict.status_code == 409
    assert len(app.state.payment_client.calls) == 1


@pytest.mark.asyncio
async def test_offer_request_rejects_digest_meters(http_client, app, tenant_headers, tenant_a):
    body = {"request_id": str(uuid.uuid4()), "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B, "renter_user_id": DEFAULT_RENTER_SUB,
            "reserved_hours": 1, "contract_meters": ["token_digest_count"]}
    response = await http_client.post("/api/v1/hypermesh/leases", headers=tenant_headers, json=body)
    assert response.status_code == 409
    assert response.json()["detail"] == "Digest meters are not available"
    assert app.state.payment_client.calls == []


@pytest.mark.asyncio
async def test_receipt_provenance_survives_catalog_changes_and_offer_replay(http_client, app, tenant_headers, tenant_a):
    from hypermesh_service.receipt_provenance import LEASE_RULESET_VERSION, throughput_version
    await http_client.get("/api/v1/hypermesh/catalog", headers=tenant_headers)
    store = app.state.hm_store
    store.reload_host_eligibility(tenant_a)
    from conftest import allow_p2_checkout
    allow_p2_checkout(store)
    entry = store.catalog_for(tenant_a)[CATALOG_LLAMA_8B]
    body = {"request_id": str(uuid.uuid4()), "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B, "renter_user_id": DEFAULT_RENTER_SUB, "reserved_hours": 1}
    first = await http_client.post('/api/v1/hypermesh/leases', headers=tenant_headers, json=body)
    assert first.status_code == 201, first.text
    lease_id = first.json()['id']
    assert 'throughput_map_version' not in first.json()
    original = await http_client.get(f'/api/v1/hypermesh/leases/{lease_id}/receipt-provenance', headers=tenant_headers)
    expected = original.json()['throughput_map_version']
    assert expected.startswith('catalog-throughput/v1:')
    store.catalog_for(tenant_a)[entry.id] = entry.model_copy(update={'tokens_per_sec': (entry.tokens_per_sec or 1) + 10})
    replay = await http_client.post('/api/v1/hypermesh/leases', headers=tenant_headers, json=body)
    assert replay.json()['id'] == lease_id
    receipt = await http_client.get(f'/api/v1/hypermesh/leases/{lease_id}/receipt-provenance', headers=tenant_headers)
    assert receipt.status_code == 200
    assert receipt.json()['ruleset_version'] == LEASE_RULESET_VERSION
    assert receipt.json()['throughput_map_version'] == expected
    assert receipt.json()['billing_record_id'] == first.json()['billing_record_id']


@pytest.mark.asyncio
async def test_receipt_provenance_cannot_read_another_tenant(http_client, app, tenant_headers, tenant_b):
    from hypermesh_service.domain.models import Lease, LeaseKind, LeaseStatus
    from datetime import UTC, datetime
    lease = Lease(id=uuid.uuid4(), tenant_id=tenant_b, kind=LeaseKind.P1_HARDWARE,
                  status=LeaseStatus.PAID, renter_user_id=uuid.UUID(DEFAULT_RENTER_SUB),
                  class_id='agx-orin-64', reserved_hours=1, created_at=datetime.now(UTC),
                  ruleset_version='private-version')
    app.state.hm_store.leases_for(tenant_b)[lease.id] = lease
    response = await http_client.get(f'/api/v1/hypermesh/leases/{lease.id}/receipt-provenance', headers=tenant_headers)
    assert response.status_code == 404 and 'private-version' not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize('missing_history', [False, True])
async def test_stale_lost_payment_recovery_keeps_original_versions(http_client, app, tenant_headers, tenant_a, monkeypatch, missing_history):
    from datetime import UTC, datetime, timedelta
    from hypermesh_service import leases
    store = app.state.hm_store
    payment = app.state.payment_client
    original = payment.create_lease_payment
    saved = None
    first_versions = None
    first_policy = None
    monkeypatch.setenv('HYPERMESH_STABLECOIN_PROCESSING_BPS', '150')
    calls = 0
    async def lost_once(**kwargs):
        nonlocal saved, first_versions, first_policy, calls
        calls += 1
        if saved is None:
            saved = await original(**kwargs)
            identifier = uuid.UUID(kwargs['metadata']['lease_id'])
            claim = store.leases_for(tenant_a)[identifier]
            if missing_history:
                claim = claim.model_copy(update={'ruleset_version': None, 'throughput_map_version': None, 'processing_fee_policy': None})
            first_policy = claim.processing_fee_policy
            first_versions = (claim.ruleset_version, claim.throughput_map_version)
            # Another renewal committed before the response was lost, so the
            # old creator's cleanup cannot remove this recoverable claim.
            store.leases_for(tenant_a)[identifier] = claim.model_copy(update={'created_at': claim.created_at + timedelta(seconds=1)})
            raise RuntimeError('lost payment response')
        return saved  # Provider lease-ID idempotency recovers the original payment.
    monkeypatch.setattr(payment, 'create_lease_payment', lost_once)
    body = {'request_id': str(uuid.uuid4()), 'kind': 'p2_loaded_model',
            'catalog_id': CATALOG_LLAMA_8B, 'renter_user_id': DEFAULT_RENTER_SUB, 'reserved_hours': 1}
    lost = await http_client.post('/api/v1/hypermesh/leases', headers=tenant_headers, json=body)
    assert lost.status_code >= 500
    identifier = uuid.UUID(payment.calls[0]['metadata']['lease_id'])
    claim = store.leases_for(tenant_a)[identifier]
    store.leases_for(tenant_a)[identifier] = claim.model_copy(update={'created_at': datetime.now(UTC) - timedelta(minutes=3)})
    catalog = store.catalog_for(tenant_a)[CATALOG_LLAMA_8B]
    store.catalog_for(tenant_a)[catalog.id] = catalog.model_copy(update={'tokens_per_sec': (catalog.tokens_per_sec or 1) + 10})
    monkeypatch.setenv('HYPERMESH_STABLECOIN_PROCESSING_BPS', '300')
    monkeypatch.setattr(leases, 'LEASE_RULESET_VERSION', 'lease-fixed-hour/v2')
    recovered = await http_client.post('/api/v1/hypermesh/leases', headers=tenant_headers, json=body)
    assert recovered.status_code == 201, recovered.text
    assert recovered.json()['billing_record_id'] == str(saved.billing_record_id)
    receipt = await http_client.get(f'/api/v1/hypermesh/leases/{identifier}/receipt-provenance', headers=tenant_headers)
    assert (receipt.json()['ruleset_version'], receipt.json()['throughput_map_version']) == first_versions
    assert calls == 1 and len(payment.calls) == 1
    store.reload_billing_state(tenant_a)
    assert store.leases_for(tenant_a)[identifier].processing_fee_policy == first_policy
    assert first_policy is None if missing_history else first_policy["processing_bps"] == 150
    assert "processing_fee_policy" not in recovered.json()


@pytest.mark.asyncio
async def test_receipt_reads_one_persisted_row_without_history_reload(http_client, app, tenant_headers, tenant_a, monkeypatch):
    body = {"request_id": str(uuid.uuid4()), 'kind': 'p2_loaded_model', 'catalog_id': CATALOG_LLAMA_8B,
            'renter_user_id': DEFAULT_RENTER_SUB, 'reserved_hours': 1}
    created = await http_client.post('/api/v1/hypermesh/leases', headers=tenant_headers, json=body)
    assert created.status_code == 201
    identifier = uuid.UUID(created.json()['id'])
    store = app.state.hm_store
    def no_scan(*args, **kwargs):
        raise AssertionError('Receipt reads must not scan tenant history')
    monkeypatch.setattr(store, 'reload_host_eligibility', no_scan)
    monkeypatch.setattr(store._persist, 'load_rows', no_scan)
    for _ in range(3):
        result = await http_client.get(f'/api/v1/hypermesh/leases/{identifier}/receipt-provenance', headers=tenant_headers)
        assert result.status_code == 200
    store._persist.delete('leases', tenant_a, identifier)
    missing = await http_client.get(f'/api/v1/hypermesh/leases/{identifier}/receipt-provenance', headers=tenant_headers)
    assert missing.status_code == 404  # Cached lease must not mask a missing owner row.


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_step", [None, "validation", "placement", "replacement"])
async def test_normal_lost_response_cleanup_preserves_receipt_versions(http_client, app, tenant_headers, tenant_a, monkeypatch, blocked_step):
    from hypermesh_service import leases
    from hypermesh_service.domain.models import LeaseStatus
    payment = app.state.payment_client
    original = payment.create_lease_payment
    saved = None
    first_versions = None
    calls = 0
    async def lost_once(**kwargs):
        nonlocal saved, first_versions, calls
        calls += 1
        if saved is None:
            saved = await original(**kwargs)
            identifier = uuid.UUID(kwargs['metadata']['lease_id'])
            claim = app.state.hm_store.leases_for(tenant_a)[identifier]
            first_versions = (claim.ruleset_version, claim.throughput_map_version)
            # Ordinary failure: do not replace/renew the caller's claim.
            raise RuntimeError('lost HTTP response after commit')
        return saved
    monkeypatch.setattr(payment, 'create_lease_payment', lost_once)
    body = {'request_id': str(uuid.uuid4()), 'kind': 'p2_loaded_model',
            'catalog_id': CATALOG_LLAMA_8B, 'renter_user_id': DEFAULT_RENTER_SUB, 'reserved_hours': 1}
    failed = await http_client.post('/api/v1/hypermesh/leases', headers=tenant_headers, json=body)
    assert failed.status_code >= 500
    store = app.state.hm_store
    identifier = uuid.UUID(payment.calls[0]['metadata']['lease_id'])
    retained = store.lease_by_id(tenant_a, identifier)
    assert retained.status is LeaseStatus.OFFERED and retained.billing_record_id is None
    assert retained.creation_intent["state"] == "pending"
    assert (retained.ruleset_version, retained.throughput_map_version) == first_versions
    assert store.active_lease_on_device(tenant_a, retained.device_id) is None
    catalog = store.catalog_for(tenant_a)[CATALOG_LLAMA_8B]
    store.catalog_for(tenant_a)[catalog.id] = catalog.model_copy(update={'tokens_per_sec': 999})
    monkeypatch.setattr(leases, 'LEASE_RULESET_VERSION', 'lease-fixed-hour/v2')
    if blocked_step is not None:
        from fastapi import HTTPException
        def unavailable(*args, **kwargs):
            raise HTTPException(503, 'temporarily unavailable')
        async def no_host(*args, **kwargs):
            unavailable()
        with monkeypatch.context() as patch:
            if blocked_step == 'validation':
                patch.setattr(leases, 'refuse_uncertified_catalog', unavailable)
            elif blocked_step == 'placement':
                patch.setattr(leases, 'pick_device_with_grace', no_host)
            else:
                patch.setattr(store, 'add_lease_unless_lab_reserved', lambda *args, **kwargs: False)
            blocked = await http_client.post('/api/v1/hypermesh/leases', headers=tenant_headers, json=body)
            assert blocked.status_code == 201  # Recovery uses the original committed placement.
        still_saved = store.lease_by_id(tenant_a, identifier)
        assert (still_saved.ruleset_version, still_saved.throughput_map_version) == first_versions
        assert calls == 1
    recovered = await http_client.post('/api/v1/hypermesh/leases', headers=tenant_headers, json=body)
    assert recovered.status_code == 201, recovered.text
    assert recovered.json()['billing_record_id'] == str(saved.billing_record_id)
    receipt = await http_client.get(f'/api/v1/hypermesh/leases/{identifier}/receipt-provenance', headers=tenant_headers)
    assert (receipt.json()['ruleset_version'], receipt.json()['throughput_map_version']) == first_versions
    assert calls == 1 and len(payment.calls) == 1


@pytest.mark.asyncio
async def test_fee_terms_persist_before_payment_and_survive_reload(http_client, app, tenant_headers, tenant_a, monkeypatch):
    from hypermesh_service.persist import dump_for_persist, _lease_from_row
    payment = app.state.payment_client
    original = payment.create_lease_payment
    monkeypatch.setenv("HYPERMESH_STABLECOIN_PROCESSING_BPS", "175")
    async def inspect(**kwargs):
        identifier = uuid.UUID(kwargs["metadata"]["lease_id"])
        app.state.hm_store.reload_billing_state(tenant_a)
        claim = app.state.hm_store.leases_for(tenant_a)[identifier]
        assert claim.processing_fee_policy["processing_bps"] == 175
        assert _lease_from_row(dump_for_persist(claim)).processing_fee_policy == claim.processing_fee_policy
        return await original(**kwargs)
    monkeypatch.setattr(payment, "create_lease_payment", inspect)
    body = {"request_id": str(uuid.uuid4()), "kind": "p2_loaded_model", "catalog_id": CATALOG_LLAMA_8B,
            "renter_user_id": DEFAULT_RENTER_SUB, "reserved_hours": 1}
    response = await http_client.post("/api/v1/hypermesh/leases", headers=tenant_headers, json=body)
    assert response.status_code == 201, response.text
    monkeypatch.setenv("HYPERMESH_STABLECOIN_PROCESSING_BPS", "250")
    store = app.state.hm_store
    store.reload_billing_state(tenant_a)
    lease = store.leases_for(tenant_a)[uuid.UUID(response.json()["id"])]
    assert lease.processing_fee_policy["processing_bps"] == 175
    assert "processing_fee_policy" not in response.json()


@pytest.mark.asyncio
async def test_offer_request_cannot_replay_under_another_verified_organization(http_client,app,tenant_headers,monkeypatch):
    from hypermesh_service.interfaces.api import routes
    original=routes.current_billing_principal
    organization=uuid.uuid4()
    async def principal(request,*args,**kwargs):
        result=await original(request,*args,**kwargs)
        request.state.billing_organization_id=organization
        return result
    monkeypatch.setattr(routes,'current_billing_principal',principal)
    body={'request_id':str(uuid.uuid4()),'kind':'p2_loaded_model','catalog_id':CATALOG_LLAMA_8B,
        'renter_user_id':DEFAULT_RENTER_SUB,'reserved_hours':1}
    first=await http_client.post('/api/v1/hypermesh/leases',headers=tenant_headers,json=body)
    assert first.status_code==201,first.text
    lease=app.state.hm_store.leases_for(__import__('hypermesh_service.seed',fromlist=['MARKETPLACE_TENANT_ID']).MARKETPLACE_TENANT_ID)[uuid.UUID(first.json()['id'])]
    assert lease.renter_organization_id==organization
    organization=uuid.uuid4()
    refused=await http_client.post('/api/v1/hypermesh/leases',headers=tenant_headers,json=body)
    assert refused.status_code==409,refused.text
