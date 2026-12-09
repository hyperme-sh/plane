"""Hypermesh pricing-round config. Lives in this service, not in infra.

The realtime round is the 15-minute call in the hypermesh-pricing v0.1.1
contract. ``HYPERMESH_PRICING_ROUNDS_ENABLED`` turns the scheduler on or off.
When that variable is unset, production stays off until Product signs off and
the test environment (``FASTAPI_ENV=test``) stays on. An empty value counts
as unset.

The engine bearer is ``PRICING_SERVICE_TOKEN``, the same variable the pricing
service reads. It is also the HMAC key for the round lottery seed. The
message is ``hypermesh-lottery-v1|<round_id>``, so the seed is not an HMAC of
the round id alone. A dedicated Key Vault secret for that HMAC is a
follow-up; this module does not add one. Infra
``refresh-test.sh`` injects it by name from Key Vault secret
``spanopticon-test-pricing-service-token``, the same way it injects
``spanopticon-test-hypermesh-internal-token``. The vault object itself is a
separate infra change. This module does not mint a secret and does not ship
a value. When rounds are enabled, an empty URL or token is a startup error
and the timer does not start. Compose may interpolate an empty token; that
does not start rounds.
"""

from __future__ import annotations

import os

ENABLED_ENV = "HYPERMESH_PRICING_ROUNDS_ENABLED"
INTERVAL_ENV = "HYPERMESH_PRICING_ROUND_INTERVAL_S"
URL_ENV = "HYPERMESH_PRICING_URL"
TOKEN_ENV = "PRICING_SERVICE_TOKEN"

# The contract's realtime round. Not a measured cadence.
DEFAULT_INTERVAL_S = 900.0

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


def _flag(raw: str | None) -> bool | None:
    if raw is None:
        return None
    text = raw.strip().lower()
    if not text:
        return None
    if text in _TRUTHY:
        return True
    if text in _FALSY:
        return False
    return None


def fastapi_env() -> str:
    return (os.environ.get("FASTAPI_ENV") or "").strip().lower()


def pricing_rounds_enabled() -> bool:
    """Explicit flag wins. Otherwise production is off and test is on."""

    flag = _flag(os.environ.get(ENABLED_ENV))
    if flag is not None:
        return flag
    env = fastapi_env()
    if env == "production":
        return False
    return env == "test"


def pricing_round_interval_s() -> float:
    """Seconds between rounds. Non-positive or non-numeric values use 900."""

    raw = (os.environ.get(INTERVAL_ENV) or "").strip()
    if not raw:
        return DEFAULT_INTERVAL_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_INTERVAL_S
    if value <= 0:
        return DEFAULT_INTERVAL_S
    return value


def pricing_service_url() -> str:
    """Base URL of hypermesh-pricing. The only name is ``HYPERMESH_PRICING_URL``."""

    return (os.environ.get(URL_ENV) or "").strip().rstrip("/")


def pricing_service_token() -> str:
    return (os.environ.get(TOKEN_ENV) or "").strip()


def pricing_rounds_block_reason() -> str | None:
    """Why the timer must stay down. None when it may start."""

    if not pricing_rounds_enabled():
        return None
    missing = [
        name
        for name, present in (
            (URL_ENV, pricing_service_url()),
            (TOKEN_ENV, pricing_service_token()),
        )
        if not present
    ]
    if not missing:
        return None
    return (
        "pricing rounds are enabled but "
        + " and ".join(missing)
        + " is empty; not starting the pricing round timer"
    )
