from unittest.mock import MagicMock
from uuid import uuid4, uuid5, NAMESPACE_URL

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service import payment_budgets as budgets


@pytest.fixture
def peer(monkeypatch):
    token = uuid4().hex
    tenant, budget = uuid4(), uuid4()
    monkeypatch.setenv(budgets.BUDGET, token)
    app = FastAPI()
    app.include_router(budgets.router)
    app.state.hm_persist = MagicMock()
    transaction = app.state.hm_persist.engine.begin.return_value
    row = dict(tenant_id=tenant, id=budget, user_id=None, label=None,
               owner_pubkey="1"*32, mint_pubkey="1"*32, allocated_lamports=10, ceiling_lamports=100)
    with TestClient(app) as client:
        client.headers["Authorization"] = "Bearer " + token
        yield client, f"/hypermesh/internal/payments/{tenant}/budgets", transaction, row


def test_reservation_and_payment_event_commit_together(peer):
    client, path, tx, row = peer
    db = tx.__enter__.return_value
    db.execute.return_value.mappings.return_value.one_or_none.side_effect = [row, None]
    operation = uuid4()
    response = client.post(f"{path}/{row['id']}/allocate",
                           json={"operation_id": str(operation), "delta_lamports": 30})
    assert response.status_code == 200
    assert response.json()["allocated_lamports"] == 40
    assert response.json()["operation_id"] == str(operation)
    tx.__exit__.assert_called_once_with(None, None, None)
    statements = [str(c.args[0]) for c in db.execute.call_args_list]
    assert "FOR UPDATE" in statements[2]
    assert "INSERT INTO payment_budget_operations" in statements[-2]
    assert "INSERT INTO service_outbox" in statements[-1]
    event = db.execute.call_args.args[1]
    business = f"{row['id']}:{operation}"
    assert event["id"] == uuid5(NAMESPACE_URL, f"payment-service:{row['tenant_id']}:{business}:budget.allocated.v1")
    assert event["envelope"]["payload"]["allocated_after"] == 40


@pytest.mark.parametrize("delta,status", [(30, 200), (31, 409)])
def test_replay_after_burn_preserves_balance(peer, delta, status):
    client, path, tx, row = peer
    db = tx.__enter__.return_value
    db.execute.return_value.mappings.return_value.one_or_none.side_effect = [
        row, dict(delta=30, allocated_after=40, ceiling=100)]
    response = client.post(f"{path}/{row['id']}/allocate",
                           json={"operation_id": str(uuid4()), "delta_lamports": delta})
    assert response.status_code == status
    if status == 200:
        assert response.json()["allocated_lamports"] == 40
    assert db.execute.call_count == 4


def test_failed_event_aborts_allocation_and_wrong_credential_never_opens_transaction(peer, monkeypatch):
    client, path, tx, row = peer
    url = f"{path}/{row['id']}/allocate"
    body = {"operation_id": str(uuid4()), "delta_lamports": 30}
    assert client.post(url, json=body, headers={"Authorization": "Bearer wrong"}).status_code == 403
    tx.__enter__.assert_not_called()
    db = tx.__enter__.return_value
    db.execute.return_value.mappings.return_value.one_or_none.side_effect = [row, None, row, None]
    assert client.post(url, json={**body, "delta_lamports": 91}).status_code == 409
    monkeypatch.setattr(budgets, "enqueue", MagicMock(side_effect=SQLAlchemyError("private")))
    response = client.post(url, json=body)
    assert response.status_code == 503 and "private" not in response.text
    assert tx.__exit__.call_args.args[0] is SQLAlchemyError


def test_create_read_and_list(peer):
    client, path, tx, row = peer
    db = tx.__enter__.return_value
    db.execute.return_value.mappings.return_value.one.return_value = row
    body = dict(owner_pubkey="1"*32, mint_pubkey="1"*32, ceiling_lamports=100)
    assert client.post(path, json=body).json()["tenant_id"] == str(row["tenant_id"])
    assert client.post(path, json={**body, "mint_pubkey": "1"*33}).status_code == 422
    db.execute.return_value.mappings.return_value.one_or_none.return_value = None
    assert client.get(f"{path}/{uuid4()}").status_code == 404
    db.scalar.return_value = 1
    db.execute.return_value.mappings.return_value.all.return_value = [row]
    assert client.get(path).json()["items"][0]["id"] == str(row["id"])


def test_settlement_burn_locks_billing_before_budget_and_replays(peer):
    import json

    client, path, tx, row = peer
    db = tx.__enter__.return_value
    billing = uuid4()
    url = f"{path}/settlements/{billing}/burn"
    meta = dict(failure_settled=True, side_effects_done=False, usdc_ledger_live_atoms=9,
                fake_usdc_budget_id=str(row["id"]), settle_side_effects={"keep_atoms": 3})
    record = dict(user_id=None, metadata=meta)
    db.execute.return_value.mappings.return_value.one_or_none.side_effect = [
        record, row, dict(record, metadata=dict(meta, ledger_side_effects_done=True)),
    ]
    response = client.post(url)
    assert response.status_code == 200
    assert response.json()["burned_atoms"] == 6
    calls = db.execute.call_args_list
    assert "billing_records" in str(calls[2].args[0]) and "FOR UPDATE" in str(calls[2].args[0])
    assert "FOR UPDATE" in str(calls[3].args[0])
    assert calls[4].args[1] == dict(tenant=row["tenant_id"], budget=row["id"], burned=6)
    patch = json.loads(calls[5].args[1]["patch"])
    assert patch["ledger_side_effects_done"] and patch["usdc_ledger_live_atoms"] == 3
    assert not patch["renter_wallet_credited"]
    tx.__exit__.assert_called_once_with(None, None, None)
    assert client.post(url).json()["burned_atoms"] == 0
    assert len(calls) == 9


@pytest.mark.parametrize("plan", [None, {}, {"keep_atoms": -1}, {"keep_atoms": True}])
def test_invalid_settlement_never_mutates_budget(peer, plan):
    client, path, tx, _ = peer
    db = tx.__enter__.return_value
    db.execute.return_value.mappings.return_value.one_or_none.return_value = dict(
        user_id=None, metadata=dict(failure_settled=True, side_effects_done=False,
                                    settle_side_effects=plan))
    assert client.post(f"{path}/settlements/{uuid4()}/burn").status_code == 409
    assert db.execute.call_count == 3
    assert tx.__exit__.call_args.args[0] is not None


@pytest.mark.parametrize("match", ["exact", "subject", "absent", "ambiguous"])
def test_create_resolves_uuid_in_one_snapshot(peer, match):
    client, path, tx, row = peer
    user = uuid4()
    db = tx.__enter__.return_value
    db.execute.return_value.all.return_value = {
        "exact": [(user, "person")],
        "subject": [(uuid4(), str(user))],
        "absent": [],
        "ambiguous": [(user, "person"), (uuid4(), str(user))],
    }[match]
    db.execute.return_value.mappings.return_value.one.return_value = row
    response = client.post(path, json=dict(owner_pubkey="1"*32, mint_pubkey="1"*32,
                                           ceiling_lamports=100, user_id=str(user)))
    calls = db.execute.call_args_list
    assert "REPEATABLE READ" in str(calls[0].args[0])
    lookup = calls[3]
    assert lookup.args[1] == dict(tenant=row["tenant_id"], id=user, marker=str(user))
    if match == "ambiguous":
        assert response.status_code == 409
        assert len(calls) == 4
        assert tx.__exit__.call_args.args[0] is not None
        return
    assert response.status_code == 200
    assert "INSERT INTO crypto_agent_budgets" in str(calls[4].args[0])
    assert calls[4].args[1]["user_id"] == (user if match == "exact" else None)
    assert calls[4].args[1]["tenant"] == row["tenant_id"]
    tx.__exit__.assert_called_once_with(None, None, None)


def test_budget_readiness_requires_dedicated_credential_and_writer(monkeypatch):
    token = uuid4().hex
    monkeypatch.setenv(budgets.BUDGET, token)
    app = FastAPI()
    app.include_router(budgets.readiness_router)
    app.include_router(budgets.router)
    app.state.hm_persist = MagicMock()
    engine = app.state.hm_persist.engine
    db = engine.begin.return_value.__enter__.return_value
    path = "/hypermesh/internal/payments/budgets/ready"
    with TestClient(app) as client:
        assert client.get(path).status_code == 403
        engine.begin.assert_not_called()
        client.headers["Authorization"] = "Bearer " + token
        db.scalar.return_value = True
        response = client.get(path)
        assert response.status_code == 204 and not response.content
        assert response.headers["cache-control"] == "no-store"
        db.scalar.return_value = False
        assert client.get(path).status_code == 503
        db.scalar.side_effect = SQLAlchemyError("private")
        response = client.get(path)
        assert response.status_code == 503 and "private" not in response.text
