"""Pricing estimates for configured processor costs."""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from decimal import Decimal


def _env_int(name, default):
    raw = os.environ.get(f"HYPERMESH_{name}", "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc


def _cents(value: int) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("amount must be nonnegative integer cents")
    return value


def _rounded_fee(amount: int, basis_points: int) -> int:
    return (_cents(amount) * basis_points + 9_999) // 10_000


@dataclass(frozen=True)
class ProcessingFeePolicy:
    processing_bps: int = 0

    def __post_init__(self) -> None:
        if type(self.processing_bps) is not int or not 0 <= self.processing_bps < 10_000:
            raise ValueError("STABLECOIN_PROCESSING_BPS must be an integer from 0 to 9999")

    @property
    def processor_fraction(self) -> Decimal:
        return Decimal(self.processing_bps) / Decimal(10_000)

    def processing_cost(self, gross_cents: int) -> int:
        return _rounded_fee(gross_cents, self.processing_bps)

    def snapshot(self) -> dict[str, object]:
        return {"version": 2, "kind": "pricing_estimate", **asdict(self)}

    def refund_costs(
        self, original_captured_cents: int, delivered_cents: int
    ) -> dict[str, int]:
        if _cents(delivered_cents) > _cents(original_captured_cents):
            raise ValueError("delivered amount exceeds the original capture")
        original = self.processing_cost(original_captured_cents)
        delivered = self.processing_cost(delivered_cents)
        return {
            "original_processing_cents": original,
            "delivered_processing_cents": delivered,
            "retained_undelivered_processing_cents": original - delivered,
        }


def configured_processing_fees() -> ProcessingFeePolicy:
    return ProcessingFeePolicy(processing_bps=_env_int("STABLECOIN_PROCESSING_BPS", 0))
