"""Late payment never purchases the time spent waiting for settlement."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from hypermesh_service import leases
from hypermesh_service.domain.models import CertJob, JobKind, LeaseStatus
from hypermesh_service.events import LEASE_ENDED_V1, PAYOUT_DUE_V1
from hypermesh_service.store import HypermeshStore
from test_lease_close import _active_lease


@pytest.fixture
def late(http_client, app, tenant_a, monkeypatch):
    now = datetime.now(UTC)
    row = _active_lease(
        tenant_a,
        uuid.uuid4(),
        billing_record_id=uuid.uuid4(),
        gross_cents=400,
        activated_at=now - timedelta(seconds=82),
    ).model_copy(
        update={
            "created_at": now - timedelta(hours=1),
            "contract_until": now - timedelta(seconds=18),
            "contract_id": uuid.uuid4(),
        }
    )
    store = app.state.hm_store
    store.leases_for(tenant_a)[row.id] = row
    monkeypatch.setattr(leases, "still_green_for_lease", lambda *_: True)
    return store, row, now


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["green", "stop", "historical"])
async def test_late_window_refunds_unavailable_time_once(
    late, payment_client, event_sink, path
):
    store, row, now = late
    if path == "historical":
        row = row.model_copy(update={"status": LeaseStatus.ENDED, "ended_at": now})
        store.leases_for(row.tenant_id)[row.id] = row

        async def finish():
            return await leases.cancel_renter_lease(
                store, row.tenant_id, row.id, payment=payment_client
            )
    elif path == "stop":
        job = CertJob(
            id=uuid.uuid4(),
            tenant_id=row.tenant_id,
            device_id=row.device_id,
            kind=JobKind.LEASE_STOP,
            lease_id=row.id,
            created_at=now,
        )
        store.jobs_for(row.tenant_id)[job.id] = job

        async def finish():
            await leases.apply_job_result(
                store,
                row.tenant_id,
                job,
                passed=True,
                image_hash=None,
                payment=payment_client,
            )
            return store.leases_for(row.tenant_id)[row.id]
    else:

        async def finish():
            return await leases.complete_green_window(
                store, row.tenant_id, row.id, payment=payment_client
            )

    done = await finish()
    assert done.status is LeaseStatus.ENDED
    assert done.gross_cents == 6  # One whole delivered minute of a $4/hour reservation.
    assert done.contract_until == row.contract_until
    assert done.activated_at == row.activated_at
    assert done.close_requested_at is not None and done.ended_at is not None
    if path == "historical":
        assert done.ended_at == now
    assert payment_client.uncharges[0]["reserved_cents"] == 400
    assert payment_client.uncharges[0]["delivered_cents"] == 6
    assert payment_client.uncharges[0]["refund_cents"] == 394
    await finish()
    assert len(payment_client.uncharges) == 1
    assert [e["event_type"] for e in event_sink].count(PAYOUT_DUE_V1) == 0
    assert [e["event_type"] for e in event_sink].count(LEASE_ENDED_V1) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("historical", [False, True])
async def test_owner_failure_keeps_original_close_time_for_another_replica(
    late, payment_client, event_sink, historical
):
    store, row, now = late
    if historical:
        row = row.model_copy(update={"status": LeaseStatus.ENDED, "ended_at": now})
        store.leases_for(row.tenant_id)[row.id] = row
    calls = []
    original = payment_client.uncharge_undelivered

    async def flaky(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise RuntimeError("owner temporarily unavailable")
        return await original(**kwargs)

    payment_client.uncharge_undelivered = flaky
    with pytest.raises(RuntimeError):
        if historical:
            await leases.cancel_renter_lease(
                store, row.tenant_id, row.id, payment=payment_client
            )
        else:
            await leases.complete_green_window(
                store, row.tenant_id, row.id, payment=payment_client
            )
    held = store.leases_for(row.tenant_id)[row.id]
    assert held.status is LeaseStatus.SUSPENDED and held.ended_at is None
    assert held.gross_cents == 400 and held.close_requested_at is not None
    assert not event_sink
    sibling = HypermeshStore(persist=store._persist)
    done = await leases.cancel_renter_lease(
        sibling, row.tenant_id, row.id, payment=payment_client
    )
    assert done.ended_at == held.close_requested_at
    assert done.gross_cents == 6
    assert calls[0] == calls[1]
    assert [e["event_type"] for e in event_sink].count(PAYOUT_DUE_V1) == 0


@pytest.mark.asyncio
async def test_concurrent_completion_reuses_checkpoint_and_publishes_one_payout(
    late, payment_client, event_sink
):
    store, row, _ = late
    sibling = HypermeshStore(persist=store._persist)
    sibling.leases_for(row.tenant_id)  # A stale replica sees ACTIVE before the claim.
    calls = []
    both = asyncio.Event()

    async def owner(**kwargs):
        calls.append(kwargs)
        if len(calls) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), timeout=5)

    payment_client.uncharge_undelivered = owner
    done = await asyncio.gather(
        *[
            leases.complete_green_window(
                s, row.tenant_id, row.id, payment=payment_client
            )
            for s in [store, sibling]
        ]
    )
    assert calls[0] == calls[1]
    assert all(r.gross_cents == 6 for r in done)
    assert [e["event_type"] for e in event_sink].count(PAYOUT_DUE_V1) == 0


@pytest.mark.asyncio
async def test_completed_full_window_keeps_full_charge(late, payment_client):
    store, row, now = late
    row = row.model_copy(
        update={
            "activated_at": now - timedelta(hours=1, seconds=30),
            "contract_until": now - timedelta(seconds=20),
        }
    )
    store.leases_for(row.tenant_id)[row.id] = row
    done = await leases.complete_green_window(
        store, row.tenant_id, row.id, payment=payment_client
    )
    assert done.gross_cents == 400
    assert payment_client.uncharges[0]["refund_cents"] == 0


@pytest.mark.asyncio
async def test_completed_window_without_payment_owner_stays_unsettled(late):
    store, row, _ = late
    with pytest.raises(HTTPException) as error:
        await leases.complete_green_window(store, row.tenant_id, row.id, payment=None)
    assert error.value.status_code == 503
    assert store.leases_for(row.tenant_id)[row.id].status is LeaseStatus.ACTIVE


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_hash", [None, "different"])
async def test_duplicate_public_stop_result_retries_original_owner_settlement(
    late, http_client, tenant_headers, payment_client, event_sink, retry_hash
):
    from conftest import agent_headers, enroll_seed_secret

    store, row, now = late
    secret = await enroll_seed_secret(http_client, tenant_headers)
    job = CertJob(
        id=uuid.uuid4(),
        tenant_id=row.tenant_id,
        device_id=row.device_id,
        kind=JobKind.LEASE_STOP,
        lease_id=row.id,
        created_at=now,
    )
    store.jobs_for(row.tenant_id)[job.id] = job
    original = payment_client.uncharge_undelivered
    calls = []

    async def fail_once(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise RuntimeError("temporary payment owner failure")
        return await original(**kwargs)

    payment_client.uncharge_undelivered = fail_once
    path = f"/api/v1/hypermesh/agent/jobs/{job.id}/result"
    headers = agent_headers(tenant_headers, secret)
    with pytest.raises(RuntimeError):
        await http_client.post(
            path,
            headers=headers,
            json={"passed": True, "image_hash": "first-stop-hash"},
        )
    original_job = store.jobs_for(row.tenant_id)[job.id].model_dump()
    held = store.leases_for(row.tenant_id)[row.id]
    assert held.status is LeaseStatus.SUSPENDED and held.ended_at is None
    result = await http_client.post(
        path, headers=headers, json={"passed": True, "image_hash": retry_hash}
    )
    assert result.status_code == 200, result.text
    done = store.leases_for(row.tenant_id)[row.id]
    assert done.ended_at == held.close_requested_at and done.gross_cents == 6
    assert calls[0] == calls[1]
    assert store.jobs_for(row.tenant_id)[job.id].model_dump() == original_job
    assert [e["event_type"] for e in event_sink].count(PAYOUT_DUE_V1) == 0
    rejected = await http_client.post(path, headers=headers, json={"passed": False})
    assert rejected.status_code == 409
    assert store.jobs_for(row.tenant_id)[job.id].model_dump() == original_job
    assert leases._enqueue_lease_stop(store, done).id == job.id
    assert not any(
        j.kind is JobKind.LEASE_STOP and j.id != job.id
        for j in store.jobs_for(row.tenant_id).values()
        if j.lease_id == row.id
    )


@pytest.mark.asyncio
async def test_complete_cannot_bypass_operator_only_early_close(
    late, http_client, tenant_headers, payment_client
):
    store, row, now = late
    row = row.model_copy(
        update={
            "activated_at": now - timedelta(minutes=1),
            "contract_until": now + timedelta(minutes=30),
        }
    )
    store.leases_for(row.tenant_id)[row.id] = row
    response = await http_client.post(
        f"/api/v1/hypermesh/leases/{row.id}/complete", headers=tenant_headers
    )
    assert response.status_code == 409
    assert store.leases_for(row.tenant_id)[row.id].status is LeaseStatus.ACTIVE
    assert not payment_client.uncharges


@pytest.mark.asyncio
async def test_historical_window_reconciliation_requires_operator(
    late, http_client, tenant_headers, payment_client
):
    from conftest import internal_settle_headers

    store, row, now = late
    row = row.model_copy(update={"status": LeaseStatus.ENDED, "ended_at": now})
    store.leases_for(row.tenant_id)[row.id] = row
    path = f"/api/v1/hypermesh/leases/{row.id}/close"
    denied = await http_client.post(path, headers=tenant_headers)
    assert denied.status_code == 403
    assert not payment_client.uncharges
    fixed = await http_client.post(path, headers=internal_settle_headers(row.tenant_id))
    assert fixed.status_code == 200 and fixed.json()["gross_cents"] == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("activated", [True, False])
async def test_frozen_window_is_not_rewritten_by_payment_or_failure(
    late, payment_client, activated
):
    from controlplane_events.payloads.payment_events import PaymentSucceededPayload

    store, row, now = late
    if not activated:
        row = row.model_copy(
            update={"activated_at": None, "status": LeaseStatus.STARTING}
        )
        store.leases_for(row.tenant_id)[row.id] = row
    assert store.claim_lease_transition(
        row.tenant_id,
        row.id,
        expect_status=row.status,
        status=LeaseStatus.SUSPENDED,
        close_requested_at=now,
    )
    before = store.leases_for(row.tenant_id)[row.id]
    await leases.apply_payment_succeeded(
        store,
        PaymentSucceededPayload(
            tenant_id=row.tenant_id,
            billing_record_id=row.billing_record_id,
            amount_cents=400,
            currency="usd",
            user_id=str(row.renter_user_id),
        ),
        payment=payment_client,
    )
    await leases.fail_lease(
        store, row.tenant_id, row.id, reason="late_stop_failure", payment=payment_client
    )
    with pytest.raises(HTTPException) as pending_enforcement:
        await leases.apply_lease_violation(
            store, row.tenant_id, row.id, action="refund", payment=payment_client
        )
    assert pending_enforcement.value.status_code == 503
    held = store.leases_for(row.tenant_id)[row.id]
    assert held.model_dump() == before.model_dump()
    assert held.failed_at is None and held.close_requested_at == now
    assert not payment_client.uncharges
    done = await leases.cancel_renter_lease(
        store, row.tenant_id, row.id, payment=payment_client
    )
    assert done.status is LeaseStatus.ENDED and done.gross_cents == (
        6 if activated else 0
    )
    replay = await leases.apply_lease_violation(
        store, row.tenant_id, row.id, action="refund", payment=payment_client
    )
    assert replay.model_dump() == done.model_dump()
    assert len(payment_client.uncharges) == 1


@pytest.mark.asyncio
async def test_zero_delivery_reconciliation_corrects_historical_lease_facts(
    late, payment_client, event_sink
):
    store, row, now = late
    row = row.model_copy(
        update={
            "status": LeaseStatus.ENDED,
            "ended_at": now,
            "activated_at": row.contract_until - timedelta(seconds=30),
        }
    )
    store.leases_for(row.tenant_id)[row.id] = row
    done = await leases.cancel_renter_lease(
        store, row.tenant_id, row.id, payment=payment_client
    )
    assert done.status is LeaseStatus.ENDED and done.gross_cents == 0
    assert payment_client.uncharges[0]["refund_cents"] == 400
    assert PAYOUT_DUE_V1 not in [e["event_type"] for e in event_sink]


@pytest.mark.asyncio
async def test_unconfigured_owner_cannot_fake_http_completion(
    late, app, http_client, tenant_headers, monkeypatch
):
    from controlplane_api.config import settings
    from hypermesh_service.payment_client import resolve_payment_client

    store, row, _ = late
    monkeypatch.delenv("HYPERMESH_PAYMENT_PROVIDER_URL", raising=False)
    app.state.payment_client = resolve_payment_client()
    response = await http_client.post(
        f"/api/v1/hypermesh/leases/{row.id}/complete", headers=tenant_headers
    )
    assert response.status_code == 503
    held = store.leases_for(row.tenant_id)[row.id]
    assert held.gross_cents == 400 and held.ended_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded_failure", [False, True])
async def test_failed_window_billing_stops_at_contract_deadline(
    late, payment_client, monkeypatch, recorded_failure
):
    store, row, now = late
    detected = now - timedelta(seconds=1)
    row = row.model_copy(update={"failed_at": detected if recorded_failure else None})
    store.leases_for(row.tenant_id)[row.id] = row
    monkeypatch.setattr(leases, "still_green_for_lease", lambda *_: False)
    await leases.complete_green_window(
        store, row.tenant_id, row.id, payment=payment_client
    )
    done = store.leases_for(row.tenant_id)[row.id]
    assert done.failed_at >= row.contract_until
    assert payment_client.uncharges[0]["failed_at"] == row.contract_until


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_retry", [False, True])
async def test_historical_repair_preserves_original_completion_across_replicas(
    late, payment_client, event_sink, owner_retry
):
    store, row, now = late
    row = row.model_copy(update={"status": LeaseStatus.ENDED, "ended_at": now})
    from hypermesh_service.transactional_events import write_transition
    write_transition(store, "leases", row)
    sibling = HypermeshStore(store._persist)  # Cache predates the original audit.
    audit = leases.record_lease_audit(
        store, row, reason="contract_window_complete", now=now
    )
    await leases._publish_lease_boundary(
        store,
        tenant_id=row.tenant_id,
        event_type=LEASE_ENDED_V1,
        payload=row.to_event_payload(),
    )
    original_event = event_sink[0]
    original_audit = audit.model_dump()
    original = payment_client.uncharge_undelivered
    calls = []

    async def owner(**kwargs):
        calls.append(kwargs)
        if owner_retry and len(calls) == 1:
            raise RuntimeError("owner temporarily unavailable")
        return await original(**kwargs)

    payment_client.uncharge_undelivered = owner
    if owner_retry:
        with pytest.raises(RuntimeError):
            await leases.cancel_renter_lease(
                store, row.tenant_id, row.id, payment=payment_client
            )
    done = await leases.cancel_renter_lease(
        sibling, row.tenant_id, row.id, payment=payment_client
    )
    assert done.status is LeaseStatus.ENDED and done.gross_cents == 6
    assert done.ended_at == now
    audits = HypermeshStore(store._persist).lease_audit_for(row.tenant_id)
    assert list(audits) == [audit.id]
    assert audits[audit.id].model_dump() == original_audit
    assert [e for e in event_sink if e["event_type"] == LEASE_ENDED_V1] == [
        original_event
    ]
    assert [e["event_type"] for e in event_sink].count(PAYOUT_DUE_V1) == 0
    assert store._persist.has_lease_completion(row.tenant_id, row.id)
    if owner_retry:
        assert calls[0] == calls[1]


async def test_stop_result_revokes_before_unavailable_digest_drain(late, payment_client, monkeypatch):
    store,row,now=late
    calls=[]
    job=CertJob(id=uuid.uuid4(),tenant_id=row.tenant_id,device_id=row.device_id,
                kind=JobKind.LEASE_STOP,lease_id=row.id,created_at=now)
    store.jobs_for(row.tenant_id)[job.id]=job
    monkeypatch.setattr(leases,'revoke_tunnels_for_lease',lambda *a:calls.append('detach'))
    monkeypatch.setattr(leases,'revoke_lease_ticket',lambda *a:calls.append('revoke'))
    async def pending(*args):
        assert calls==['detach','revoke']
        raise HTTPException(503,'counts pending')
    monkeypatch.setattr('hypermesh_service.meter_gateway.drain',pending)
    with pytest.raises(HTTPException,match='counts pending'):
        await leases.apply_job_result(store,row.tenant_id,job,passed=True,image_hash=None,payment=payment_client)
    assert not payment_client.uncharges


@pytest.mark.parametrize('owner_available', [False, True])
async def test_digest_window_revokes_before_pending_owners(late, payment_client, monkeypatch, owner_available):
    store,row,now=late
    row=row.model_copy(update={'creation_intent':{'state':'confirmed','meter_terms':{'meters':['token_digest_count']}}})
    store.leases_for(row.tenant_id)[row.id]=row
    calls=[]
    monkeypatch.setattr(leases,'revoke_tunnels_for_lease',lambda *a:calls.append('detach'))
    monkeypatch.setattr(leases,'revoke_lease_ticket',lambda *a:calls.append('revoke'))
    async def pending(*args):
        assert calls==['detach','revoke']
        raise HTTPException(503,'counts pending')
    monkeypatch.setattr('hypermesh_service.meter_gateway.drain',pending)
    with pytest.raises(HTTPException):
        await leases._complete_lease_window(store,row,payment=payment_client if owner_available else None)
    assert calls==['detach','revoke']
    assert not payment_client.uncharges
