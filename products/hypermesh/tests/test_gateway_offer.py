"""Named withdrawal uses renter authorization and observes committed owner state."""

import copy
import pytest
from hypermesh_service import gateway_offer as offer

LEASE = "80803f15-2707-4787-a998-32d26130638f"


class Control:
    base = offer.BASE
    tenant_id = "test-tenant"

    def __init__(self):
        self.row = dict(
            id=LEASE,
            tenant_id=self.tenant_id,
            renter_user_id="actor",
            device_id="host",
            status="offered",
            ended_at=None,
        )
        self.calls = []
        self.post = "success"

    def call(self, method, path, body=None, *, timeout=60):
        assert 0 < timeout <= 15
        assert path.startswith(f"/api/v1/hypermesh/leases/{LEASE}")
        self.calls.append((method, path))
        if method == "POST":
            assert path.endswith("/close") and body == {}
            if self.post == "race":
                self.row["status"] = "paid"
                return 403, {}
            if self.post == "denied":
                return 403, {}
            self.row.update(status="refunded", ended_at="2026-10-16T10:00:00Z")
            if self.post == "lost":
                raise OSError("private response body")
            return 200, copy.deepcopy(self.row)
        return 200, copy.deepcopy(self.row)


def run(control, lease_id=LEASE):
    offer.withdraw_offer(control, lease_id=lease_id, subject="actor", device_id="host")


@pytest.mark.parametrize("reply", ["success", "lost"])
def test_withdraw_observes_committed_owner_after_command(reply):
    c = Control()
    c.post = reply
    run(c)
    assert [m for m, _ in c.calls] == ["GET", "POST", "GET"]
    assert c.row["status"] == "refunded"


@pytest.mark.parametrize(
    "field,value",
    [
        ("id", "other"),
        ("tenant_id", "foreign"),
        ("renter_user_id", "foreign"),
        ("device_id", "foreign"),
        ("status", "paid"),
        ("status", "starting"),
        ("status", "active"),
        ("status", "refunded"),
    ],
)
def test_refuse_foreign_or_settled_target_before_command(field, value):
    c = Control()
    c.row[field] = value
    with pytest.raises(offer.OfferWithdrawalError, match="unpaid offer"):
        run(c)
    assert [m for m, _ in c.calls] == ["GET"]


@pytest.mark.parametrize("reply", ["race", "denied"])
def test_owner_denial_or_concurrent_payment_blocks_new_attempt(reply):
    c = Control()
    c.post = reply
    with pytest.raises(offer.OfferWithdrawalError, match="not confirmed"):
        run(c)
    assert [m for m, _ in c.calls] == ["GET", "POST", "GET"]


@pytest.mark.parametrize("lease_id", ["../close", "", "not-a-uuid"])
def test_invalid_identifier_makes_no_owner_call(lease_id):
    c = Control()
    with pytest.raises(offer.OfferWithdrawalError, match="Invalid"):
        run(c, lease_id)
    assert c.calls == []


def test_non_test_api_and_expired_budget_make_no_owner_call(monkeypatch):
    c = Control()
    c.base = "https://api.hyperme.sh"
    with pytest.raises(offer.OfferWithdrawalError):
        run(c)
    c.base = offer.BASE
    c.credential_deadline = 10
    monkeypatch.setattr(offer.time, "monotonic", lambda: 10)
    with pytest.raises(offer.OfferWithdrawalError, match="budget exhausted"):
        run(c)
    assert c.calls == []
