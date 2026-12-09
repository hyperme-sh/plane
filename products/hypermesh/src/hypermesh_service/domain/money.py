"""Money and platform-take arithmetic for Hypermesh leases."""

from __future__ import annotations

import os

from hypermesh_service.domain.models import LeaseKind

TAKE_BPS_P1_ENV = "HYPERMESH_TAKE_BPS_P1"
TAKE_BPS_P2_ENV = "HYPERMESH_TAKE_BPS_P2"
TAKE_BPS_MIN = 0
TAKE_BPS_MAX = 10_000
PROCESSING_FIXED_CENTS = 0
USDC_ATOMS_PER_CENT = 10_000


class TakeBpsError(ValueError):
    """Explicit take-rate configuration is missing or invalid."""


def require_take_bps(value: object) -> int:
    if type(value) is not int:
        raise ValueError(f"take bps must be an integer from {TAKE_BPS_MIN} to {TAKE_BPS_MAX}")
    if value < TAKE_BPS_MIN or value > TAKE_BPS_MAX:
        raise ValueError(f"take bps must be an integer from {TAKE_BPS_MIN} to {TAKE_BPS_MAX}")
    return value


def platform_take_cents(gross: int, bps: int) -> int:
    require_take_bps(bps)
    return gross * bps // 10_000


def host_net_cents(gross: int, bps: int) -> int:
    return gross - platform_take_cents(gross, bps)


def processing_fee_cents(gross: int, bps: int | None = None) -> int:
    if bps is None:
        from hypermesh_service.processing_fees import configured_processing_fees
        bps = configured_processing_fees().processing_bps
    require_take_bps(bps)
    return gross * bps // 10_000 + PROCESSING_FIXED_CENTS


def usdc_atoms_from_cents(cents: int) -> int:
    return cents * USDC_ATOMS_PER_CENT


def _configured_bps(name: str) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        raise TakeBpsError(f"{name} must be explicitly configured")
    try:
        return require_take_bps(int(raw))
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer from 0 to 10000") from exc


def configured_take_bps(kind: LeaseKind | str) -> int:
    p1 = _configured_bps(TAKE_BPS_P1_ENV)
    p2 = _configured_bps(TAKE_BPS_P2_ENV)
    value = kind.value if isinstance(kind, LeaseKind) else kind
    if value == LeaseKind.P1_HARDWARE.value:
        return p1
    if value == LeaseKind.P2_LOADED_MODEL.value:
        return p2
    raise ValueError(f"unsupported lease kind {value!r}")


def validate_take_rates() -> dict[str, int]:
    """Require the same declared settings consumed by payment provider."""
    return {kind.value: configured_take_bps(kind) for kind in LeaseKind}