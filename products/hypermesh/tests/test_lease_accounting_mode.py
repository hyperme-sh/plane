"""Exercise normal Plane accounting selection without a payment_client override."""
import pytest

from conftest import DEFAULT_RENTER_SUB
from hypermesh_service import accounting
from hypermesh_service.payment_client import FakePaymentClient
from test_usd_lease_checkout import offer


@pytest.fixture
def payment_client(monkeypatch):
    monkeypatch.setenv("ACCOUNTING_BACKEND", "none")
    payment = FakePaymentClient(currency="usd", actor_sub=DEFAULT_RENTER_SUB)

    def resolve(override):
        assert override is None
        return payment

    monkeypatch.setattr("hypermesh_service.app.resolve_payment_client", resolve)
    return None


async def test_normal_startup_without_accounting_offers_usd(app, http_client, tenant_headers):
    assert app.state.hm_store.accounting is None
    lease = await offer(app, http_client, tenant_headers)
    assert lease.accounting_backend is None
    assert lease.billing_record_id
    assert lease.creation_intent["amount_cents"] > 0


@pytest.mark.parametrize("mode", [None, "internal", "http"])
def test_default_and_configured_adapters_still_attach(monkeypatch, mode):
    backend = object()
    monkeypatch.setattr(accounting, "configured_backend", lambda *args, **kwargs: backend)
    adapter = accounting.configured({} if mode is None else {"ACCOUNTING_BACKEND": mode})
    assert adapter.mode == (mode or "internal")
    assert adapter.backend is backend
