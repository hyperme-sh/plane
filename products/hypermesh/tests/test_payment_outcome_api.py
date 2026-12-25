from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
import uuid
import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers
from hypermesh_service.payment_outcome_api import read_outcomes, payment_outcomes


def storage(rows):
    class Session:
        def execute(self, statement, params):
            if "set_config" not in str(statement):
                assert "service_outbox" not in str(statement)
                assert (
                    params["tenant"] == uuid.UUID(rows[0]["lease"]["tenant_id"])
                    if rows
                    else True
                )
            return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: rows))

    @contextmanager
    def session():
        yield Session()

    return SimpleNamespace(session_factory=session)


def row():
    tenant, billing, lease = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    now = datetime.now(timezone.utc).isoformat()
    return (
        tenant,
        billing,
        dict(
            lease=dict(
                id=str(lease),
                tenant_id=str(tenant),
                billing_record_id=str(billing),
                status="ended",
                activated_at=now,
                ended_at=now,
                kind="p1_hardware",
                gross_cents=100,
            ),
            wallet="test-wallet",
            host_org=uuid.uuid4(),
        ),
    )


def test_terminal_committed_state_exposes_start_and_end_without_outbox():
    tenant, billing, value = row()
    result = read_outcomes(storage([value]), tenant, billing)
    assert [x["envelope"]["payload"]["outcome"] for x in result["outcomes"]] == [
        "started",
        "ended",
    ]
    assert [
        x["envelope"]["payload"]["delivered_cents"] for x in result["outcomes"]
    ] == [0, 100]
    assert result == read_outcomes(storage([value]), tenant, billing)


def test_ambiguous_payment_refused():
    tenant, billing, value = row()
    with pytest.raises(HTTPException) as error:
        read_outcomes(storage([value, value]), tenant, billing)
    assert error.value.status_code == 409


@pytest.mark.parametrize(
    "token,tenant,status",
    [
        ("", str(uuid.uuid4()), 401),
        ("wrong", str(uuid.uuid4()), 401),
        ("secret", "bad", 400),
    ],
    ids=["missing-token","wrong-token","invalid-tenant"],
)
def test_owner_read_auth_before_storage(monkeypatch, token, tenant, status):
    monkeypatch.setenv("PLANE_PAYMENT_READ_TOKEN", "secret")
    request = SimpleNamespace(
        headers=Headers({"authorization": "Bearer " + token, "X-Tenant-ID": tenant})
    )
    with pytest.raises(HTTPException) as error:
        payment_outcomes(request, uuid.uuid4())
    assert error.value.status_code == status


def test_checkout_uses_creation_price_and_requires_current_readiness():
    tenant, billing, value = row()
    lease = value["lease"]
    lease.update(
        status="offered",
        activated_at=None,
        ended_at=None,
        contract_id=str(uuid.uuid4()),
        contract_until=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        gross_cents=1,
        payment_currency="usd",
        renter_user_id=str(uuid.uuid4()),
        renter_organization_id=str(uuid.uuid4()),
        creation_intent={
            "state": "confirmed",
            "amount_cents": 1000,
            "actor_sub": "renter",
        },
    )
    result = read_outcomes(storage([value]), tenant, billing, readiness=lambda _: True)
    assert result["checkout"]["amount_cents"] == 1000
    assert result["checkout"]["start_ready"] is True
    assert result["checkout"]["user_id"] == lease["renter_user_id"]
    assert "buyer_use" not in result["checkout"]
    assert (
        read_outcomes(storage([value]), tenant, billing)["checkout"]["start_ready"]
        is False
    )
    for field, invalid in [
        ("contract_id", None),
        ("contract_until", None),
        (
            "contract_until",
            (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
        ),
        ("contract_until", "invalid"),
        ("status", "failed"),
        ("payment_currency", "usdc"),
        ("refund_pending", {"state": "pending"}),
        ("renter_organization_id", None),
    ]:
        old = lease.get(field)
        lease[field] = invalid
        assert (
            read_outcomes(storage([value]), tenant, billing, readiness=lambda _: True)[
                "checkout"
            ]["start_ready"]
            is False
        )
        lease[field] = old

    for buyer_use in ("business", "personal", "exempt"):
        lease["creation_intent"]["metadata"] = {"buyer_use": buyer_use}
        quote = read_outcomes(storage([value]), tenant, billing, readiness=lambda _: True)["checkout"]
        if buyer_use == "exempt":
            assert "buyer_use" not in quote
            assert quote["start_ready"] is False
        else:
            assert quote["buyer_use"] == buyer_use
            assert quote["start_ready"] is True


def test_checkout_refuses_frozen_offer_expiry_before_contract_deadline():
    from hypermesh_service.payment_outcome_api import checkout_quote

    lease = dict(
        status="offered",
        contract_id=str(uuid.uuid4()),
        contract_until=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        payment_currency="usd",
        renter_organization_id=str(uuid.uuid4()),
        creation_intent=dict(
            state="confirmed",
            actor_sub="renter",
            amount_cents=100,
            checkout_expires_at=(
                datetime.now(timezone.utc) - timedelta(seconds=1)
            ).isoformat(),
        ),
    )
    assert checkout_quote(lease, lambda _: True)["start_ready"] is False


@pytest.mark.parametrize("currency,org_present,count", [("usd",True,2),("usdc",True,0),("usd",False,0)])
def test_wallet_free_usd_outcomes_keep_host_organization_binding(currency,org_present,count):
    tenant,billing,value=row()
    value['lease']['payment_currency']=currency
    value['wallet']=None
    if not org_present:value['host_org']=None
    result=read_outcomes(storage([value]),tenant,billing)
    assert len(result['outcomes'])==count
    if count:
        facts=[entry['envelope']['payload'] for entry in result['outcomes']]
        assert [fact['outcome'] for fact in facts]==['started','ended']
        assert [fact['delivered_cents'] for fact in facts]==[0,100]
        assert all(fact['host_wallet'] is None for fact in facts)
        assert all(fact['host_org_id']==str(value['host_org']) for fact in facts)
        assert result==read_outcomes(storage([value]),tenant,billing)
