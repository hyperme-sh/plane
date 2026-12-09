"""Class envelope band check for enrolled compact-cert.

Lab soaks write the envelope. Compact-cert must post a timed sample that sits
inside that band (decode_tok_s ±10%, thermal within slack). Missing envelope
or missing sample fails closed — do not green the host.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from math import isfinite
from typing import Protocol

# Product has not published final SLA bands yet. These gates keep compact-cert
# honest without re-soaking the catalog.
DECODE_TOLERANCE = 0.10
THERMAL_SLACK_C = 15.0
SERIES_MAX_RELATIVE_SPREAD = 2 * DECODE_TOLERANCE

NO_ENVELOPE = "no class envelope"
NO_ENVELOPE_DECODE = "envelope has no decode_tok_s"
NO_SAMPLE = "no timed sample"
DECODE_OUTSIDE = "decode_tok_s outside class band"
THERMAL_OUTSIDE = "thermal outside class band"


class EnvelopeLike(Protocol):
    decode_tok_s: float | None
    thermal_c: float | None


@dataclass(frozen=True)
class BandVerdict:
    ok: bool
    reason: str = ""


def within_class_band(
    *,
    decode_tok_s: float | None,
    thermal_c: float | None,
    envelope: EnvelopeLike | None,
    tolerance: float = DECODE_TOLERANCE,
    upper_tolerance: float | None = None,
) -> BandVerdict:
    """Return ok when the sample sits inside the lab envelope band."""

    if envelope is None:
        return BandVerdict(False, NO_ENVELOPE)
    baseline = envelope.decode_tok_s
    if baseline is None or not isfinite(baseline) or baseline <= 0:
        return BandVerdict(False, NO_ENVELOPE_DECODE)
    if decode_tok_s is None or not isfinite(decode_tok_s) or decode_tok_s <= 0:
        return BandVerdict(False, NO_SAMPLE)
    upper = tolerance if upper_tolerance is None else upper_tolerance
    if not (0 <= tolerance < 1 and 0 <= upper < 1):
        return BandVerdict(False, "invalid class tolerance")
    # Preserve inclusive decimal boundaries from JSON measurements.
    reference = Decimal(str(baseline))
    band = Decimal(str(tolerance))
    lo = reference * (1 - band)
    hi = reference * (1 + Decimal(str(upper)))
    if not (lo <= Decimal(str(decode_tok_s)) <= hi):
        return BandVerdict(False, DECODE_OUTSIDE)
    env_thermal = envelope.thermal_c
    if env_thermal is not None and thermal_c is not None:
        if thermal_c > env_thermal + THERMAL_SLACK_C:
            return BandVerdict(False, THERMAL_OUTSIDE)
    return BandVerdict(True)
