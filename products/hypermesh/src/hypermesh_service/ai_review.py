"""AIuditor review session journal and attempt metering for ai-service."""

from __future__ import annotations

import json
import os
import time
from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any
from uuid import UUID

REVIEW_CLASSES = frozenset({"aiuditor.review", "aiuditor.internal_evaluation"})
_COST_SETTING = "AI_REVIEW_MODEL_COSTS_JSON"


class ReviewError(Exception):
    _STATUS = {
        "not_found": 404,
        "input_conflict": 409,
        "attempt_conflict": 409,
        "conflict": 409,
        "review_funding_exhausted": 409,
        "invalid_request": 422,
        "unavailable": 503,
    }

    def __init__(self, code: str, *, detail: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self._detail = detail

    @property
    def status_code(self) -> int:
        return self._STATUS.get(self.code, 409)

    @property
    def http_detail(self) -> str:
        return self._detail if self._detail is not None else self.code


def _now() -> int:
    return int(time.time())


def _quantize(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.0000000001"), rounding=ROUND_HALF_UP)


def _cost_str(value: Decimal) -> str:
    return format(_quantize(value).normalize(), "f")


def _stale_seconds() -> int:
    return max(1, int(os.getenv("AI_REVIEW_SESSION_STALE_SECONDS", "900")))


def _subject_metadata(subject: dict[str, Any]) -> dict[str, Any]:
    allowed = ("tenant_id", "organization_id", "lease_id", "task_id", "user_id", "local_only")
    return {key: subject[key] for key in allowed if key in subject}


def _rate_decimal(spec: dict[str, Any], key: str) -> Decimal:
    try:
        value = Decimal(str(spec.get(key, 0)))
    except (InvalidOperation, ValueError, TypeError):
        raise ReviewError("unavailable", detail=f"{_COST_SETTING} is invalid") from None
    if not value.is_finite() or value < 0:
        raise ReviewError("unavailable", detail=f"{_COST_SETTING} is invalid")
    return value


def _cost_rates() -> dict[str, dict[str, Decimal]]:
    raw = os.getenv(_COST_SETTING, "").strip()
    if not raw:
        raise ReviewError("unavailable", detail=f"{_COST_SETTING} is not configured")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise ReviewError("unavailable", detail=f"{_COST_SETTING} is invalid") from None
    if not isinstance(data, dict):
        raise ReviewError("unavailable", detail=f"{_COST_SETTING} is invalid")
    rates: dict[str, dict[str, Decimal]] = {}
    for name, spec in data.items():
        if not isinstance(spec, dict):
            raise ReviewError("unavailable", detail=f"{_COST_SETTING} is invalid")
        rates[str(name)] = {
            "input_per_million": _rate_decimal(spec, "input_per_million"),
            "output_per_million": _rate_decimal(spec, "output_per_million"),
            "complete_flat_usd": _rate_decimal(spec, "complete_flat_usd"),
        }
    return rates


def _resolve_model_spec(
    rates: dict[str, dict[str, Decimal]], model: str,
) -> tuple[dict[str, Decimal], bool]:
    spec = rates.get(model)
    if spec is not None:
        return spec, False
    spec = rates.get("default")
    if spec is not None:
        return spec, True
    raise ReviewError(
        "unavailable",
        detail=(
            f"model {model!r} has no rate in {_COST_SETTING} and no default entry"
        ),
    )


def _model_rates(model: str) -> dict[str, Decimal]:
    spec, _via_default = _resolve_model_spec(_cost_rates(), model)
    return spec


def _rates_response(spec: dict[str, Decimal], *, via_default: bool) -> dict[str, Any]:
    return {
        "input_per_million": _cost_str(spec["input_per_million"]),
        "output_per_million": _cost_str(spec["output_per_million"]),
        "complete_flat_usd": _cost_str(spec["complete_flat_usd"]),
        "via_default": via_default,
    }


def ensure_cost_configuration() -> None:
    """Verify ``AI_REVIEW_MODEL_COSTS_JSON`` is present and parses."""
    _cost_rates()


def ensure_model_cost_configuration(model: str) -> None:
    """Verify the given model has a configured rate (including via ``default``)."""
    _model_rates(model)


def format_cost_usd(value: Decimal) -> str:
    return _cost_str(value)


def subject_metadata(subject: dict[str, Any]) -> dict[str, Any]:
    return _subject_metadata(subject)


def lookup_model_rates(model_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Return configured rates for each model id; used by ai-service model selection."""
    if not model_ids:
        raise ReviewError("invalid_request")
    rates = _cost_rates()
    resolved: dict[str, dict[str, Any]] = {}
    for model in model_ids:
        if not isinstance(model, str) or not model.strip():
            raise ReviewError("invalid_request")
        spec, via_default = _resolve_model_spec(rates, model)
        resolved[model] = _rates_response(spec, via_default=via_default)
    return resolved


def compute_attempt_cost(*, model: str, input_tokens: int, output_tokens: int, outcome: str) -> Decimal:
    rates = _model_rates(model)
    if outcome == "complete" and rates["complete_flat_usd"] > 0:
        return _quantize(rates["complete_flat_usd"])
    million = Decimal(1_000_000)
    value = (
        Decimal(input_tokens) * rates["input_per_million"] / million
        + Decimal(output_tokens) * rates["output_per_million"] / million
    )
    return _quantize(value)


def _funding_enabled() -> bool:
    enabled = os.getenv("AI_REVIEW_FUNDING_ENABLED", "true").strip().lower()
    return enabled not in ("0", "false", "no", "off")


def _platform_only(review_class: str, client_flag: bool) -> bool:
    if review_class == "aiuditor.internal_evaluation":
        return True
    return client_flag is True


def _stale(row: dict[str, Any]) -> bool:
    stage = row.get("stage")
    if stage not in ("prepared", "running"):
        return False
    marker = row.get("running_at") if stage == "running" else row.get("prepared_at")
    if type(marker) is not int:
        return False
    return _now() - marker >= _stale_seconds()


def _read_row(row: dict[str, Any]) -> dict[str, Any]:
    payload = dict(row)
    if payload.get("stage") == "complete":
        return {
            "stage": "complete",
            "input_fingerprint": payload.get("input_fingerprint"),
            "attempts_started": payload.get("attempts_started", 0),
            "status": payload.get("status"),
            "reason": payload.get("reason"),
            "attempts": payload.get("attempts", 0),
            "model_used": payload.get("model_used"),
            "usage": payload.get("usage"),
        }
    return {
        "stage": payload.get("stage"),
        "input_fingerprint": payload.get("input_fingerprint"),
        "attempts_started": payload.get("attempts_started", 0),
    }


class PostgresReviewJournal:
    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    @asynccontextmanager
    async def transaction(self, tenant_id: UUID, request_id: UUID, *, initial: dict[str, Any] | None = None):
        import psycopg
        from psycopg.types.json import Jsonb

        key = (str(tenant_id), request_id)
        try:
            async with await psycopg.AsyncConnection.connect(self.dsn, connect_timeout=2) as conn:
                await conn.execute("SET LOCAL statement_timeout = '10s'")
                await conn.execute("SET LOCAL lock_timeout = '5s'")
                await conn.execute(
                    "SELECT set_config('app.current_tenant_id',%s,true)",
                    (str(tenant_id),),
                )
                if initial is not None:
                    await conn.execute(
                        """INSERT INTO ai_review_requests (tenant_id, request_id, state)
                           VALUES (%s,%s,%s) ON CONFLICT DO NOTHING""",
                        (key[0], key[1], Jsonb(initial)),
                    )
                cursor = await conn.execute(
                    """SELECT state FROM ai_review_requests
                       WHERE tenant_id=%s AND request_id=%s FOR UPDATE""",
                    key,
                )
                result = await cursor.fetchone()
                if result is None:
                    raise ReviewError("not_found")
                row = dict(result[0])
                if _stale(row):
                    expired = dict(row)
                    await conn.execute(
                        "DELETE FROM ai_review_requests WHERE tenant_id=%s AND request_id=%s",
                        key,
                    )
                    if initial is None:
                        raise ReviewError("not_found")
                    expired_fp = expired.get("input_fingerprint")
                    incoming_fp = initial.get("input_fingerprint")
                    if (
                        expired_fp is not None
                        and incoming_fp is not None
                        and expired_fp != incoming_fp
                    ):
                        raise ReviewError("input_conflict")
                    recovery = dict(initial)
                    hydrated = await self._hydrate_attempt_state(conn, tenant_id, request_id)
                    if hydrated:
                        recovery.update(hydrated)
                    await conn.execute(
                        """INSERT INTO ai_review_requests (tenant_id, request_id, state)
                           VALUES (%s,%s,%s)""",
                        (key[0], key[1], Jsonb(recovery)),
                    )
                    row = recovery
                yield row, conn
                await conn.execute(
                    """UPDATE ai_review_requests SET state=%s, updated_at=now()
                       WHERE tenant_id=%s AND request_id=%s""",
                    (Jsonb(row), key[0], key[1]),
                )
        except psycopg.Error:
            raise ReviewError("unavailable") from None

    async def read(self, tenant_id: UUID, request_id: UUID) -> dict[str, Any]:
        async with self.transaction(tenant_id, request_id) as (row, _conn):
            return _read_row(row)

    async def prepare(
        self,
        tenant_id: UUID,
        request_id: UUID,
        *,
        input_fingerprint: str,
        review_class: str,
        subject: dict[str, Any],
    ) -> dict[str, Any]:
        if review_class not in REVIEW_CLASSES:
            raise ReviewError("invalid_request")
        funding_exhausted = not _funding_enabled() and review_class == "aiuditor.review"
        initial = {
            "stage": "prepared",
            "input_fingerprint": input_fingerprint,
            "review_class": review_class,
            "subject": _subject_metadata(subject),
            "attempts_started": 0,
            "begun_attempts": [],
            "measurements": {},
            "prepared_at": _now(),
        }
        result: dict[str, Any] | None = None
        async with self.transaction(tenant_id, request_id, initial=initial) as (row, _conn):
            stored = row.get("input_fingerprint")
            if stored is not None and stored != input_fingerprint:
                raise ReviewError("input_conflict")
            if row.get("stage") == "complete":
                result = _read_row(row)
            elif row.get("stage") == "running":
                if not row.get("measurements"):
                    raise ReviewError("conflict")
                if not funding_exhausted:
                    result = {
                        "stage": "running",
                        "input_fingerprint": row["input_fingerprint"],
                        "attempts_started": row.get("attempts_started", 0),
                    }
            else:
                if row.get("stage") != "prepared":
                    row.clear()
                    row.update(initial)
                row["prepared_at"] = _now()
                result = {"stage": "prepared", "input_fingerprint": row["input_fingerprint"]}
        if funding_exhausted and (result is None or result.get("stage") != "complete"):
            raise ReviewError("review_funding_exhausted")
        return result

    async def begin_attempt(
        self,
        tenant_id: UUID,
        request_id: UUID,
        *,
        attempt: int,
        platform_only: bool,
        model: str | None = None,
    ) -> dict[str, Any]:
        if attempt not in (1, 2):
            raise ReviewError("invalid_request")
        if model is not None:
            _model_rates(model)
        else:
            _cost_rates()
        async with self.transaction(tenant_id, request_id) as (row, _conn):
            if row.get("stage") not in ("prepared", "running"):
                raise ReviewError("conflict")
            begun = list(row.get("begun_attempts") or [])
            if attempt in begun:
                raise ReviewError("attempt_conflict")
            begun.append(attempt)
            row["begun_attempts"] = begun
            row["attempts_started"] = max(int(row.get("attempts_started") or 0), attempt)
            row["stage"] = "running"
            row["running_at"] = _now()
            row["last_begin_platform_only"] = platform_only
            return {"accepted": True}

    async def measured(
        self,
        tenant_id: UUID,
        request_id: UUID,
        *,
        attempt: int,
        outcome: str,
        model: str,
        provider: str,
        input_tokens: int,
        output_tokens: int,
        platform_only: bool,
    ) -> dict[str, Any]:
        if attempt not in (1, 2):
            raise ReviewError("invalid_request")
        if input_tokens < 0 or output_tokens < 0:
            raise ReviewError("invalid_request")
        async with self.transaction(tenant_id, request_id) as (row, conn):
            if row.get("stage") != "running":
                raise ReviewError("conflict")
            begun = row.get("begun_attempts") or []
            if attempt not in begun:
                raise ReviewError("conflict")
            review_class = row.get("review_class")
            if review_class not in REVIEW_CLASSES:
                raise ReviewError("conflict")
            measurements: dict[str, Any] = dict(row.get("measurements") or {})
            key = str(attempt)
            if key in measurements:
                prior = measurements[key]
                same = (
                    prior.get("outcome") == outcome
                    and prior.get("model") == model
                    and prior.get("provider") == provider
                    and prior.get("input_tokens") == input_tokens
                    and prior.get("output_tokens") == output_tokens
                    and prior.get("platform_only") == _platform_only(review_class, platform_only)
                )
                if same:
                    return {
                        "cost_usd": str(prior["cost_usd"]),
                        "platform_only": prior["platform_only"],
                    }
                raise ReviewError("conflict")
            metered_platform_only = _platform_only(review_class, platform_only)
            cost = compute_attempt_cost(
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                outcome=outcome,
            )
            try:
                await self._insert_attempt(
                    conn,
                    tenant_id,
                    request_id,
                    attempt=attempt,
                    review_class=review_class,
                    outcome=outcome,
                    model=model,
                    provider=provider,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cost_usd=cost,
                    platform_only=metered_platform_only,
                )
            except Exception as exc:
                import psycopg

                if isinstance(exc, psycopg.errors.UniqueViolation):
                    raise ReviewError("conflict") from None
                raise
            measured = {
                "outcome": outcome,
                "model": model,
                "provider": provider,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "platform_only": metered_platform_only,
                "cost_usd": _cost_str(cost),
            }
            measurements[key] = measured
            row["measurements"] = measurements
            return {"cost_usd": _cost_str(cost), "platform_only": metered_platform_only}

    async def finish(
        self,
        tenant_id: UUID,
        request_id: UUID,
        *,
        status: str,
        reason: str | None,
        attempts: int,
        model_used: str | None,
        usage: dict[str, Any],
    ) -> dict[str, Any]:
        async with self.transaction(tenant_id, request_id) as (row, conn):
            if row.get("stage") == "complete":
                return _read_row(row)
            if row.get("stage") not in ("prepared", "running"):
                raise ReviewError("conflict")
            review_class = row.get("review_class")
            if review_class not in REVIEW_CLASSES:
                raise ReviewError("conflict")
            begun = list(row.get("begun_attempts") or [])
            measurements = dict(row.get("measurements") or {})
            if any(str(attempt) not in measurements for attempt in begun):
                raise ReviewError("conflict")
            input_tokens = int(usage.get("input_tokens") or 0)
            output_tokens = int(usage.get("output_tokens") or 0)
            customer_cost = Decimal(0)
            for entry in measurements.values():
                if review_class == "aiuditor.review" and not entry.get("platform_only"):
                    customer_cost += Decimal(str(entry["cost_usd"]))
            customer_cost = _quantize(customer_cost)
            if review_class == "aiuditor.review":
                await self._insert_customer_usage(
                    conn,
                    tenant_id,
                    request_id,
                    review_class=review_class,
                    status=status,
                    subject=row.get("subject") or {},
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cost_usd=customer_cost,
                )
            row.update(
                {
                    "stage": "complete",
                    "status": status,
                    "reason": reason,
                    "attempts": attempts,
                    "model_used": model_used,
                    "usage": {
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                        "cost_usd": _cost_str(customer_cost if review_class == "aiuditor.review" else Decimal(0)),
                    },
                }
            )
            return _read_row(row)

    @staticmethod
    async def _hydrate_attempt_state(conn, tenant_id: UUID, request_id: UUID) -> dict[str, Any] | None:
        cursor = await conn.execute(
            """SELECT attempt, outcome, model, provider, input_tokens, output_tokens,
                      cost_usd, platform_only
               FROM plane_ai_review_attempts
               WHERE tenant_id=%s AND request_id=%s
               ORDER BY attempt""",
            (str(tenant_id), request_id),
        )
        rows = await cursor.fetchall()
        if not rows:
            return None
        measurements: dict[str, Any] = {}
        begun: list[int] = []
        for attempt, outcome, model, provider, inp, out, cost, platform_only in rows:
            begun.append(int(attempt))
            measurements[str(attempt)] = {
                "outcome": outcome,
                "model": model,
                "provider": provider,
                "input_tokens": int(inp),
                "output_tokens": int(out),
                "platform_only": platform_only,
                "cost_usd": _cost_str(Decimal(str(cost))),
            }
        return {
            "begun_attempts": begun,
            "measurements": measurements,
            "attempts_started": max(begun),
            "stage": "running",
            "running_at": _now(),
        }

    @staticmethod
    async def _insert_attempt(
        conn,
        tenant_id: UUID,
        request_id: UUID,
        *,
        attempt: int,
        review_class: str,
        outcome: str,
        model: str,
        provider: str,
        input_tokens: int,
        output_tokens: int,
        cost_usd: Decimal,
        platform_only: bool,
    ) -> None:
        await conn.execute(
            """INSERT INTO plane_ai_review_attempts
               (tenant_id, request_id, attempt, review_class, outcome, model, provider,
                input_tokens, output_tokens, cost_usd, platform_only)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                str(tenant_id),
                request_id,
                attempt,
                review_class,
                outcome,
                model,
                provider,
                input_tokens,
                output_tokens,
                cost_usd,
                platform_only,
            ),
        )

    @staticmethod
    async def _insert_customer_usage(
        conn,
        tenant_id: UUID,
        request_id: UUID,
        *,
        review_class: str,
        status: str,
        subject: dict[str, Any],
        input_tokens: int,
        output_tokens: int,
        cost_usd: Decimal,
    ) -> None:
        """Persist per-request calibration totals; pricing absorbs review cost, not a renter debit."""
        organization_id = subject.get("organization_id")
        user_id = subject.get("user_id")
        await conn.execute(
            """INSERT INTO plane_ai_review_usage
               (tenant_id, request_id, review_class, status, organization_id, user_id,
                input_tokens, output_tokens, cost_usd)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (tenant_id, request_id) DO NOTHING""",
            (
                str(tenant_id),
                request_id,
                review_class,
                status,
                organization_id,
                user_id,
                input_tokens,
                output_tokens,
                cost_usd,
            ),
        )