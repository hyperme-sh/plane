"""Owner decisions survive lost responses without trusting event money fields."""

from datetime import timedelta
import uuid

import pytest
from fastapi import HTTPException
from hypermesh_service import lease_reconciliation as recovery
from hypermesh_service.domain.models import LeaseStatus, JobKind
from hypermesh_service.leases import apply_payment_succeeded
from controlplane_events.payloads.payment_events import PaymentSucceededPayload
from test_p0d_payment_bind import _ready_agx, _lease_body
from hypermesh_service.seed import MARKETPLACE_TENANT_ID


async def offer(app, http_client, tenant_headers):
    _ready_agx(app)
    body = _lease_body()
    response = await http_client.post(
        "/api/v1/hypermesh/leases", headers=tenant_headers, json=body
    )
    assert response.status_code == 201, response.text
    store = app.state.hm_store
    return store.leases_for(MARKETPLACE_TENANT_ID)[uuid.UUID(response.json()["id"])]


async def sweep(app, **kwargs):
    await recovery.sweep_once(
        app.state.hm_store,
        app.state.payment_client,
        app.state.contract_client,
        **kwargs
    )


@pytest.mark.asyncio
async def test_missing_key_is_422_before_any_owner_write(
    app, http_client, tenant_headers
):
    _ready_agx(app)
    body = _lease_body()
    body.pop("request_id")
    response = await http_client.post(
        "/api/v1/hypermesh/leases", headers=tenant_headers, json=body
    )
    assert response.status_code == 422
    assert app.state.payment_client.calls == []
    assert app.state.contract_client.calls == []
    assert not app.state.hm_store.leases_for(MARKETPLACE_TENANT_ID)


@pytest.mark.asyncio
async def test_periodic_owner_read_starts_without_any_event(
    app, http_client, tenant_headers
):
    lease = await offer(app, http_client, tenant_headers)
    await sweep(app)
    store = app.state.hm_store
    assert store.leases_for(lease.tenant_id)[lease.id].status is LeaseStatus.STARTING
    audits = dict(store.lease_audit[lease.tenant_id])
    await sweep(app)
    assert store.lease_audit[lease.tenant_id] == audits
    assert (
        len(
            [
                j
                for j in store.jobs_for(lease.tenant_id).values()
                if j.lease_id == lease.id and j.kind is JobKind.LEASE_START
            ]
        )
        == 1
    )


@pytest.mark.asyncio
async def test_forged_event_cannot_settle_or_change_owner_amount(
    app, http_client, tenant_headers
):
    lease = await offer(app, http_client, tenant_headers)
    payment = app.state.payment_client
    owner = payment.owner_records[(str(lease.tenant_id), str(lease.id))]
    owner["status"] = "pending"
    forged = PaymentSucceededPayload(
        tenant_id=lease.tenant_id,
        billing_record_id=lease.billing_record_id,
        amount_cents=999999,
        currency="usd",
        user_id=uuid.uuid4(),
    )
    result = await apply_payment_succeeded(app.state.hm_store, forged, payment)
    assert result.status is LeaseStatus.OFFERED
    owner.update(status="succeeded", amount_cents=2300, currency="usdc")
    result = await apply_payment_succeeded(app.state.hm_store, forged, payment)
    assert result.status is LeaseStatus.STARTING
    assert result.gross_cents == 2300 and result.payment_currency == "usdc"
    audits = dict(app.state.hm_store.lease_audit[lease.tenant_id])
    await apply_payment_succeeded(app.state.hm_store, forged, payment)
    assert app.state.hm_store.lease_audit[lease.tenant_id] == audits


@pytest.mark.asyncio
async def test_refund_ack_crash_retries_frozen_key_once(
    app, http_client, tenant_headers, monkeypatch
):
    lease = await offer(app, http_client, tenant_headers)
    store, payment = app.state.hm_store, app.state.payment_client
    original = recovery.commit_decision

    def crash_ack(*args, **kwargs):
        if kwargs["operation"].startswith("refund-ack:"):
            raise RuntimeError("ack write lost")
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(recovery, "commit_decision", crash_ack)
        with pytest.raises(RuntimeError, match="ack write lost"):
            await recovery.request_refund(store, lease, payment, "host_unavailable")
    store.reload_billing_state(lease.tenant_id)
    pending = store.leases_for(lease.tenant_id)[lease.id]
    assert pending.status is LeaseStatus.SUSPENDED and pending.refund_pending
    frozen = dict(pending.refund_pending)
    assert len(payment.uncharges) == 1
    await sweep(app)
    final = store.leases_for(lease.tenant_id)[lease.id]
    assert final.status is LeaseStatus.REFUNDED and final.gross_cents == 0
    assert final.refund_pending == frozen | {"state": "acknowledged"}
    await sweep(app)
    assert len(payment.uncharges) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "checkpoint", ["payment_response", "contract_response", "confirmation"]
)
async def test_creation_recovers_from_each_committed_boundary(
    app, http_client, tenant_headers, monkeypatch, checkpoint
):
    _ready_agx(app)
    body = _lease_body()
    payment, contract = app.state.payment_client, app.state.contract_client
    with monkeypatch.context() as patch:
        if checkpoint == "payment_response":
            original = payment.create_lease_payment

            async def lost(**kwargs):
                await original(**kwargs)
                raise RuntimeError("lost payment response")

            patch.setattr(payment, "create_lease_payment", lost)
        elif checkpoint == "contract_response":
            original = contract.fulfill

            async def lost(**kwargs):
                await original(**kwargs)
                raise RuntimeError("lost contract response")

            patch.setattr(contract, "fulfill", lost)
        else:
            original = recovery.commit_decision

            def lost(*args, **kwargs):
                if kwargs["operation"] == "intent-confirmed":
                    raise RuntimeError("confirmation write lost")
                return original(*args, **kwargs)

            patch.setattr(recovery, "commit_decision", lost)
        response = await http_client.post(
            "/api/v1/hypermesh/leases", headers=tenant_headers, json=body
        )
        assert response.status_code >= 500
    store = app.state.hm_store
    store.reload_billing_state(MARKETPLACE_TENANT_ID)
    (lease,) = store.leases_for(MARKETPLACE_TENANT_ID).values()
    assert lease.creation_intent["state"] == "pending"
    assert "Bearer" not in str(lease.creation_intent)
    await sweep(app)
    final = store.leases_for(lease.tenant_id)[lease.id]
    assert final.creation_intent["state"] == "confirmed"
    assert final.status is LeaseStatus.STARTING
    assert len(payment.calls) == 1
    replay = await http_client.post(
        "/api/v1/hypermesh/leases", headers=tenant_headers, json=body
    )
    assert replay.status_code == 201 and replay.json()["id"] == str(lease.id)
    changed = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=body | {"reserved_hours": 2},
    )
    assert changed.status_code == 409


@pytest.mark.asyncio
async def test_abandoned_intent_aborts_then_refunds_a_late_payment(
    app, http_client, tenant_headers, monkeypatch
):
    _ready_agx(app)
    payment = app.state.payment_client
    captured = {}

    async def disconnected(**kwargs):
        captured.update(kwargs)
        raise RuntimeError("disconnected before payment commit")

    with monkeypatch.context() as patch:
        patch.setattr(payment, "create_lease_payment", disconnected)
        response = await http_client.post(
            "/api/v1/hypermesh/leases", headers=tenant_headers, json=_lease_body()
        )
        assert response.status_code >= 500
    store = app.state.hm_store
    (lease,) = store.leases_for(MARKETPLACE_TENANT_ID).values()
    await sweep(app, now=lease.created_at + timedelta(minutes=6))
    assert (
        store.leases_for(lease.tenant_id)[lease.id].creation_intent["state"]
        == "aborted"
    )
    await payment.create_lease_payment(**captured)
    await sweep(app)
    final = store.leases_for(lease.tenant_id)[lease.id]
    assert final.status is LeaseStatus.REFUNDED
    assert len(payment.uncharges) == 1
    await sweep(app)
    assert len(payment.uncharges) == 1


def test_payment_wakeup_never_reads_financial_event_fields():
    import ast
    import inspect
    from hypermesh_service import leases

    for function in (
        leases.apply_payment_succeeded,
        leases._apply_owned_payment_succeeded,
    ):
        tree = ast.parse(inspect.getsource(function))
        fields = {
            node.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "payload"
        }
        assert fields <= {"tenant_id", "billing_record_id"}
        assert not any(
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and node.value.id == "payload"
            for node in ast.walk(tree)
        )


@pytest.mark.asyncio
async def test_crash_before_refund_call_leaves_a_frozen_retry(
    app, http_client, tenant_headers, monkeypatch
):
    lease = await offer(app, http_client, tenant_headers)
    store, payment = app.state.hm_store, app.state.payment_client
    original = payment.uncharge_undelivered
    submitted = []

    async def unavailable(**kwargs):
        submitted.append(kwargs)
        raise RuntimeError("connection failed before submission")

    with monkeypatch.context() as patch:
        patch.setattr(payment, "uncharge_undelivered", unavailable)
        with pytest.raises(RuntimeError):
            await recovery.request_refund(store, lease, payment, "host_unavailable")
    pending = store.leases_for(lease.tenant_id)[lease.id]
    assert payment.uncharges == []
    frozen = pending.refund_pending["key"]

    async def recovered(**kwargs):
        assert kwargs == submitted[0]
        await original(**kwargs)

    monkeypatch.setattr(payment, "uncharge_undelivered", recovered)
    await sweep(app)
    await sweep(app)
    assert len(payment.uncharges) == 1
    assert store.leases_for(lease.tenant_id)[lease.id].refund_pending["key"] == frozen


def test_decision_uses_only_plane_session_factory_and_has_no_remote_io():
    import ast
    import inspect
    from hypermesh_service import lease_transactions

    tree = ast.parse(inspect.getsource(lease_transactions.commit_decision))
    factories = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "_session_factory"
    ]
    assert len(factories) == 1
    assert ast.unparse(factories[0].func.value) == "persist"
    assert not any(isinstance(node, ast.Await) for node in ast.walk(tree))
    forbidden = {
        "create_engine",
        "connect",
        "begin",
        "AsyncClient",
        "Client",
        "read_lease_payment",
        "create_lease_payment",
        "uncharge_undelivered",
        "fulfill",
    }
    calls = {
        node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, (ast.Attribute, ast.Name))
    }
    assert not calls.intersection(forbidden)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr
            in {"execute", "scalars", "scalar", "commit", "flush", "add"}
        ):
            root = node.func.value
            while isinstance(root, (ast.Call, ast.Attribute)):
                root = root.func if isinstance(root, ast.Call) else root.value
            assert isinstance(root, ast.Name) and root.id == "session"


@pytest.mark.asyncio
async def test_pending_owner_answer_cannot_use_the_old_paid_mutator(
    app, http_client, tenant_headers, monkeypatch
):
    lease = await offer(app, http_client, tenant_headers)
    payment = app.state.payment_client
    payment.owner_records[(str(lease.tenant_id), str(lease.id))]["status"] = "pending"

    async def forbidden(*args):
        raise AssertionError("Preliminary paid mutation is forbidden")

    monkeypatch.setattr(app.state.hm_store, "claim_payment_binding", forbidden)
    result = await apply_payment_succeeded(
        app.state.hm_store,
        PaymentSucceededPayload(
            tenant_id=lease.tenant_id, billing_record_id=lease.billing_record_id
        ),
        payment,
    )
    assert result.status is LeaseStatus.OFFERED


@pytest.mark.asyncio
async def test_sweep_preserves_completed_start_while_waiting_for_tunnel(
    app, http_client, tenant_headers
):
    from hypermesh_service.domain.models import JobStatus

    lease = await offer(app, http_client, tenant_headers)
    await sweep(app)
    store = app.state.hm_store
    start = store.lease_start_job(lease.tenant_id, lease.id)
    store.jobs_for(lease.tenant_id)[start.id] = start.model_copy(
        update={"status": JobStatus.PASSED}
    )
    store.jobs[lease.tenant_id] = {}  # Another replica must query persisted starts.
    await sweep(app)
    persisted = store._persist.rows["jobs"][str(lease.tenant_id)]
    starts = [
        row
        for row in persisted.values()
        if row.get("lease_id") == str(lease.id) and row["kind"] == "lease_start"
    ]
    assert len(starts) == 1 and starts[0]["status"] == "passed"


@pytest.mark.asyncio
async def test_cancelled_unbound_intent_refunds_owner_payment(
    app, http_client, tenant_headers, monkeypatch
):
    from hypermesh_service.leases import cancel_renter_lease

    _ready_agx(app)
    payment = app.state.payment_client
    original = payment.create_lease_payment

    async def lost(**kwargs):
        await original(**kwargs)
        raise RuntimeError("lost committed payment response")

    with monkeypatch.context() as patch:
        patch.setattr(payment, "create_lease_payment", lost)
        response = await http_client.post(
            "/api/v1/hypermesh/leases", headers=tenant_headers, json=_lease_body()
        )
        assert response.status_code >= 500
    store = app.state.hm_store
    (lease,) = store.leases_for(MARKETPLACE_TENANT_ID).values()
    assert lease.billing_record_id is None
    await cancel_renter_lease(store, lease.tenant_id, lease.id, offered_only=True)
    await sweep(app)
    await sweep(app)
    final = store.leases_for(lease.tenant_id)[lease.id]
    assert final.status is LeaseStatus.REFUNDED and final.billing_record_id
    assert final.refund_pending["state"] == "acknowledged"
    assert len(payment.calls) == len(payment.uncharges) == 1
    assert app.state.contract_client.calls == []


@pytest.mark.asyncio
async def test_sweep_skips_terminal_history_and_never_reloads_all_billing_rows(
    app, http_client, tenant_headers, monkeypatch
):
    lease = await offer(app, http_client, tenant_headers)
    store = app.state.hm_store
    for _ in range(100):
        ended = lease.model_copy(
            update={"id": uuid.uuid4(), "status": LeaseStatus.ENDED}
        )
        store.leases_for(lease.tenant_id)[ended.id] = ended
    app.state.payment_client.owner_records[(str(lease.tenant_id), str(lease.id))][
        "status"
    ] = "pending"

    def forbidden(*args):
        raise AssertionError("Whole billing history hydration is forbidden")

    monkeypatch.setattr(store, "reload_billing_state", forbidden)
    loaded = []
    original = store.lease_by_id

    def tracked(tenant, identifier):
        loaded.append(identifier)
        return original(tenant, identifier)

    monkeypatch.setattr(store, "lease_by_id", tracked)
    await sweep(app)
    assert loaded == [lease.id]


@pytest.mark.asyncio
async def test_owner_decision_reuses_only_fully_stopped_closing_capacity(app, http_client, tenant_headers):
    from datetime import datetime, UTC
    from hypermesh_service.leases import revoke_lease_ticket, _enqueue_lease_stop
    from hypermesh_service.lease_transactions import commit_decision
    from hypermesh_service.domain.models import JobStatus
    lease = await offer(app, http_client, tenant_headers)
    store = app.state.hm_store
    closing = lease.model_copy(update={'id':uuid.uuid4(), 'status':LeaseStatus.SUSPENDED,
        'close_requested_at':datetime.now(UTC), 'creation_intent':None})
    store.leases_for(lease.tenant_id)[closing.id] = closing
    def claim():
        return commit_decision(store, lease, expected={'status':LeaseStatus.OFFERED},
            updates={'status':LeaseStatus.PAID}, operation='closing-capacity', host_free=True)
    assert claim() is None
    revoke_lease_ticket(store, lease.tenant_id, closing.id)
    assert claim() is None
    stop = _enqueue_lease_stop(store, closing)
    assert claim() is None
    store.jobs_for(lease.tenant_id)[stop.id] = stop.model_copy(update={'status':JobStatus.FAILED})
    assert claim() is None
    store.jobs_for(lease.tenant_id)[stop.id] = stop.model_copy(update={'status':JobStatus.PASSED})
    assert claim().status is LeaseStatus.PAID


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [LeaseStatus.REFUNDED, LeaseStatus.FAILED, LeaseStatus.ENDED])
async def test_terminal_self_use_intents_do_not_create_permanent_scan_work(app, http_client, tenant_headers, monkeypatch, status):
    lease = await offer(app, http_client, tenant_headers)
    store = app.state.hm_store
    terminal = lease.model_copy(update={'self_use':True, 'status':status, 'billing_record_id':None,
        'creation_intent':lease.creation_intent | {'state':'pending'}})
    store.leases_for(lease.tenant_id)[lease.id] = terminal
    def forbidden(*args):
        raise AssertionError('Closed self-use intent must not take a callback claim')
    monkeypatch.setattr(store, 'payment_callback_lock', forbidden)
    from hypermesh_service.lease_transactions import recovery_candidates
    assert recovery_candidates(store, lease.tenant_id) == []
    await sweep(app)

@pytest.mark.asyncio
async def test_checkout_with_an_empty_override_and_no_owner_record_is_pending(payment_client):
    tenant_id, billing_record_id = uuid.uuid4(), uuid.uuid4()
    payment_client.delegate._checkout_rows[tenant_id, billing_record_id] = {}
    status = await payment_client.payment_status(tenant_id=tenant_id, billing_record_id=billing_record_id)
    assert status.status == "pending"
