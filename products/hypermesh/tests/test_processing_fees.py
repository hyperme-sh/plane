"""Pricing assumptions remain distinct from provider-observed costs."""
from decimal import Decimal, ROUND_CEILING
from types import SimpleNamespace

import pytest

from hypermesh_service.processing_fees import ProcessingFeePolicy, configured_processing_fees
from hypermesh_service.pricing_round import _put_processor


@pytest.fixture(autouse=True)
def clean_policy(monkeypatch):
    monkeypatch.delenv("HYPERMESH_STABLECOIN_PROCESSING_BPS", raising=False)


def test_default_and_frozen_policy_after_environment_change(monkeypatch):
    assert configured_processing_fees().processing_cost(10000) == 0
    monkeypatch.setenv("HYPERMESH_STABLECOIN_PROCESSING_BPS", "72")
    policy = configured_processing_fees()
    frozen = policy.snapshot()
    monkeypatch.setenv("HYPERMESH_STABLECOIN_PROCESSING_BPS", "200")
    assert configured_processing_fees().processing_cost(10000) == 200
    assert policy.snapshot() == frozen and policy.processing_cost(10000) == 72
    assert frozen["kind"] == "pricing_estimate"
    assert frozen["version"] == 2


@pytest.mark.parametrize("raw", ["-1", "10000", "1.5", "NaN", "infinity", "true"])
def test_invalid_rate_refuses_configuration(monkeypatch, raw):
    monkeypatch.setenv("HYPERMESH_STABLECOIN_PROCESSING_BPS", raw)
    with pytest.raises(ValueError):
        configured_processing_fees()


@pytest.mark.parametrize("delivered,cost,retained", [(10000, 72, 0), (5000, 36, 36), (0, 0, 72)])
def test_refunds_keep_original_processing_cost(delivered, cost, retained):
    assert ProcessingFeePolicy(processing_bps=72).refund_costs(10000, delivered) == {
        "original_processing_cents": 72, "delivered_processing_cents": cost,
        "retained_undelivered_processing_cents": retained,
    }


def test_quote_inputs_default_to_stablecoin_rate_and_preserve_explicit_cost():
    cost = SimpleNamespace(processor_pct=None, processor_fixed_cents=None, expected_hours_per_txn=None)
    body = {}
    _put_processor(body, cost)
    assert Decimal(body["processor_pct"]) == Decimal("0")
    cost.processor_pct = Decimal("2.9")
    _put_processor(body, cost)
    assert Decimal(body["processor_pct"]) == Decimal("0.029")


@pytest.mark.parametrize("floor,take", [(1000, 800), (1, 800), (100000, 1500)])
def test_grossed_up_reserve_covers_host_floor_after_take_and_processor(floor, take):
    policy = ProcessingFeePolicy(processing_bps=72)
    # Same floor contract as the pricing service: floor / (1 - take - processor).
    gross = int((Decimal(floor) / (1 - Decimal(take) / 10000 - policy.processor_fraction))
                .to_integral_value(rounding=ROUND_CEILING))
    host_net = gross - (gross * take // 10000) - policy.processing_cost(gross)
    assert host_net >= floor


@pytest.mark.parametrize("captured,delivered", [(True, 0), (-1, 0), (100, 101)])
def test_invalid_amounts_do_not_produce_cost_estimates(captured, delivered):
    with pytest.raises(ValueError):
        ProcessingFeePolicy().refund_costs(captured, delivered)


@pytest.mark.asyncio
async def test_invalid_policy_refuses_service_startup(monkeypatch):
    from asgi_lifespan import LifespanManager
    from hypermesh_service.app import create_app
    monkeypatch.setenv("HYPERMESH_STABLECOIN_PROCESSING_BPS", "invalid")
    from hypermesh_service.payment_client import FakePaymentClient
    app = create_app(enable_db_middleware=False, test_event_sink=[], payment_client=FakePaymentClient())
    with pytest.raises(ValueError, match="STABLECOIN_PROCESSING_BPS"):
        async with LifespanManager(app):
            pytest.fail("invalid policy was accepted at startup")
