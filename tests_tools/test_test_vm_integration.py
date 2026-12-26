import importlib.util
from pathlib import Path
from unittest.mock import Mock

import pytest

spec = importlib.util.spec_from_file_location(
    "vm_integration", Path(__file__).resolve().parents[1] / "scripts/test_vm_integration.py")
vm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vm)


def test_cross_suite_and_false_results_refused():
    doc = dict(suite="pricing-http", project="plane-test", passed=True)
    vm.verify("pricing-http", doc)
    for update in ({"passed": 1}, {"suite": "hypermesh-web"}, {"project": "prod"}):
        with pytest.raises(ValueError):
            vm.verify("pricing-http", {**doc, **update})


def test_payment_checks_both_access_and_persistence(monkeypatch):
    monkeypatch.setenv("PLANE_SERVICE_URL", "https://payment.test.hyperme.sh:8443")
    monkeypatch.setenv("PLANE_PAYMENT_BUDGET_TOKEN", "fixture")
    client = Mock()
    client.get.side_effect = [Mock(status_code=403), Mock(status_code=204, headers={"cache-control":"no-store"})]
    vm.payment(client)
    client.get.side_effect = [Mock(status_code=204)]
    with pytest.raises(ValueError):
        vm.payment(client)


def test_degraded_prices_refused():
    client = Mock()
    client.get.return_value.json.return_value = {
        "ruleset": {"active": True, "version": "v1"}, "pools": [{"pool_id": "x", "degraded": True}]}
    with pytest.raises(ValueError):
        vm.prices(client)


@pytest.mark.parametrize("scheme", ["postgresql", "postgresql+asyncpg", "postgresql+psycopg"])
def test_sync_url(scheme):
    assert vm.sync_url(scheme + "://postgres/plane") == "postgresql+psycopg://postgres/plane"
