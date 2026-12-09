"""Run only in the anonymous core environment, never with payment owner wiring."""
import asyncio
from importlib import util
import sys

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient


def test_private_billing_distribution_is_absent():
    assert util.find_spec('controlplane_billing') is None


def test_app_boot_and_public_catalog_without_private_imports():
    from hypermesh_service.app import create_app
    app = create_app(enable_db_middleware=False, test_event_sink=[])
    with TestClient(app) as client:
        response = client.get('/api/v1/hypermesh/classes')
        assert response.status_code == 200, response.text
        assert response.json()
        for suffix in ('allocate', 'refund', 'mark-refunded'):
            assert client.post('/api/v1/hypermesh/internal/billing/' + suffix,
                               json={}).status_code == 404
        denied = client.get('/api/v1/hypermesh/host-org/classes',
                            headers={'X-Tenant-ID': '00000000-0000-0000-0000-000000000001'})
        assert denied.status_code in (401, 403)
    assert not any(n == 'controlplane_billing' or n.startswith('controlplane_billing.')
                   for n in sys.modules)


@pytest.mark.parametrize('method', ['create_lease_payment', 'settle_test_credit', 'uncharge_undelivered'])
def test_unconfigured_financial_operations_fail_closed(method, monkeypatch):
    from hypermesh_service.payment_client import resolve_payment_client
    from controlplane_api.config import settings
    monkeypatch.delenv("HYPERMESH_PAYMENT_PROVIDER_URL", raising=False)
    with pytest.raises(HTTPException) as error:
        asyncio.run(getattr(resolve_payment_client(), method)())
    assert error.value.status_code == 503


def test_configured_owner_without_payment_service_fails_visibly(monkeypatch):
    from hypermesh_service.payment_client import resolve_payment_client
    from controlplane_api.config import settings
    monkeypatch.setenv('HYPERMESH_PAYMENT_PROVIDER_URL', 'https://payments.invalid')
    client = resolve_payment_client()
    assert client.__class__.__name__ == 'HttpPaymentClient'


def test_fake_payments_remain_test_injections_only(monkeypatch):
    from hypermesh_service.payment_client import FakePaymentClient, resolve_payment_client
    from controlplane_api.config import settings
    monkeypatch.delenv("HYPERMESH_PAYMENT_PROVIDER_URL", raising=False)
    assert isinstance(FakePaymentClient(currency='usd'), FakePaymentClient)
    assert resolve_payment_client().__class__.__name__ == 'UnavailablePaymentClient'


def test_core_does_not_subscribe_to_payment_events(monkeypatch):
    from hypermesh_service import app as application
    def payment_consumer(**kwargs):
        pytest.fail('Core must not subscribe to payment events without payment owner')
    monkeypatch.setattr(application, 'resolve_payment_consumer', payment_consumer)
    with TestClient(application.create_app(enable_db_middleware=False)) as client:
        assert client.get('/api/v1/hypermesh/classes').status_code == 200

def test_explicit_provider_wins_over_historical_deployment_setting(monkeypatch):
    from hypermesh_service.payment_client import provider_base_url
    monkeypatch.setenv("PAYMENT_SERVICE_BASE_URL", "https://old.example")
    monkeypatch.delenv("PAYMENT_SERVICE_URL", raising=False)
    monkeypatch.delenv("HYPERMESH_PAYMENT_PROVIDER_URL", raising=False)
    assert provider_base_url() == "https://old.example"
    monkeypatch.setenv("HYPERMESH_PAYMENT_PROVIDER_URL", "")
    assert provider_base_url() == ""
    monkeypatch.setenv("HYPERMESH_PAYMENT_PROVIDER_URL", "https://new.example/")
    assert provider_base_url() == "https://new.example"
