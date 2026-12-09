"""Fixed-window lease amounts from catalog or hardware rates."""

from __future__ import annotations

from hypermesh_service.domain.models import LeaseKind


def lease_amount_cents(
    *,
    kind: str,
    reserved_hours: int,
    loaded_hour_min_cents: int | None = None,
    hourly_rate_cents: int | None = None,
) -> int:
    if reserved_hours <= 0:
        return 0
    if kind == LeaseKind.P1_HARDWARE.value:
        rate = hourly_rate_cents or 0
    elif kind == LeaseKind.P2_LOADED_MODEL.value:
        rate = loaded_hour_min_cents or 0
    else:
        return 0
    if rate <= 0:
        return 0
    return rate * reserved_hours


def failure_charge(reserved_cents: int, duration_seconds: int, used_seconds: int) -> tuple[int, int]:
    """Time-based failure settlement. Both bounds apply to the reserved window."""
    if min(reserved_cents, duration_seconds, used_seconds) < 0:
        raise ValueError("Failure settlement requires nonnegative amounts and times")
    used = min(duration_seconds, used_seconds)
    if not reserved_cents or duration_seconds < 15 * 60 or used * 100 <= 30 * duration_seconds:
        return 0, 0
    return reserved_cents * used // duration_seconds, used
