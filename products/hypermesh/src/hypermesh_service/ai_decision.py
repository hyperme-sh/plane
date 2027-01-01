"""Decision class session journal and attempt metering for ai-service."""

from __future__ import annotations

import os
import time
from contextlib import asynccontextmanager
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from uuid import UUID, NAMESPACE_URL, uuid5

from hypermesh_service.ai_review import (
    ReviewError,
    compute_attempt_cost,
    ensure_cost_configuration,
    ensure_model_cost_configuration,
    format_cost_usd,
    subject_metadata,
)


def _now() -> int:
    return int(time.time())


def _stale_seconds() -> int:
    return max(1, int(os.getenv("AI_REVIEW_SESSION_STALE_SECONDS", "900")))


def _quantize(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.0000000001"), rounding=ROUND_HALF_UP)

DECISION_CLASSES = frozenset({
    "decision.model_review",
    "decision.model_selection",
    "decision.pricing_advice",
    "decision.placement_advice",
})
ENABLED_DECISION_CLASSES = frozenset({
    "decision.model_review", "decision.model_selection", "decision.pricing_advice",
})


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
            "attempts": payload.get("attempts"),
            "model_used": payload.get("model_used"),
            "usage": payload.get("usage"),
        }
    return {
        "stage": payload.get("stage"),
        "input_fingerprint": payload.get("input_fingerprint"),
        "attempts_started": payload.get("attempts_started", 0),
    }


def _validate_class(decision_class: str) -> None:
    if decision_class not in DECISION_CLASSES:
        raise ReviewError("invalid_request")
    if decision_class not in ENABLED_DECISION_CLASSES:
        raise ReviewError("invalid_request")


def _metering_flags(
    *,
    platform_only: bool,
    hourly_internal: bool,
    customer_key: bool,
) -> tuple[bool, bool, bool]:
    if platform_only and (hourly_internal or customer_key):
        raise ReviewError("invalid_request")
    if hourly_internal and customer_key:
        raise ReviewError("invalid_request")
    return platform_only, hourly_internal, customer_key


def _customer_token_totals(measurements: dict[str, Any]) -> tuple[int, int]:
    """Sum tokens from attempts that bill as customer token usage."""
    input_tokens = 0
    output_tokens = 0
    for entry in measurements.values():
        if entry.get("platform_only") or entry.get("hourly_internal") or entry.get("customer_key"):
            continue
        input_tokens += int(entry["input_tokens"])
        output_tokens += int(entry["output_tokens"])
    return input_tokens, output_tokens


def _customer_token_totals_by_model(measurements: dict[str, Any]) -> dict[str, tuple[int, int]]:
    totals: dict[str, tuple[int, int]] = {}
    for entry in measurements.values():
        if entry.get("platform_only") or entry.get("hourly_internal") or entry.get("customer_key"):
            continue
        model = str(entry.get("model") or "unknown")
        billed_input, billed_output = totals.get(model, (0, 0))
        totals[model] = (
            billed_input + int(entry["input_tokens"]),
            billed_output + int(entry["output_tokens"]),
        )
    return totals


def _task_id(subject: dict[str, Any]) -> UUID | None:
    raw = subject.get("task_id")
    if raw is None:
        return None
    try:
        return UUID(str(raw))
    except (TypeError, ValueError):
        raise ReviewError("invalid_request") from None


async def _bind_task(conn, tenant_id, caller, row):
    subject = row["subject"]
    task_id = _task_id(subject)
    if task_id is None:
        return
    cursor = await conn.execute(
        """SELECT billing, user_id, organization_id FROM ai_decision_tasks
           WHERE tenant_id=%s AND caller=%s AND task_id=%s AND expires_at > clock_timestamp()""",
        (tenant_id, caller, task_id),
    )
    binding = await cursor.fetchone()
    if binding is None:
        raise ReviewError("not_found")
    billing, user_id, organization_id = binding
    row["task_billing"] = billing
    for key, value in (("user_id", user_id), ("organization_id", organization_id)):
        subject[key] = str(value) if value is not None else None


def _check_task_metering(row, flags, *, failed_first=False):
    billing = row.get("task_billing")
    if billing is None:
        return
    expected = (billing == "platform", billing == "hourly", billing == "customer_key")
    if failed_first:
        expected = (True, False, False)
    if flags != expected:
        raise ReviewError("invalid_request")


class PostgresDecisionJournal:
    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    @staticmethod
    def _session_key(tenant_id: UUID, caller: str, decision_class: str, request_id: UUID) -> tuple:
        return (str(tenant_id), caller, decision_class, request_id)

    @asynccontextmanager
    async def transaction(
        self,
        tenant_id: UUID,
        caller: str,
        decision_class: str,
        request_id: UUID,
        *,
        initial: dict[str, Any] | None = None,
    ):
        import psycopg
        from psycopg.types.json import Jsonb

        key = self._session_key(tenant_id, caller, decision_class, request_id)
        try:
            async with await psycopg.AsyncConnection.connect(self.dsn, connect_timeout=2) as conn:
                await conn.execute("SET LOCAL statement_timeout = '10s'")
                await conn.execute("SET LOCAL lock_timeout = '5s'")
                await conn.execute(
                    "SELECT set_config('app.current_tenant_id',%s,true)",
                    (key[0],),
                )
                if initial is not None:
                    await conn.execute(
                        """INSERT INTO ai_decision_requests
                           (tenant_id, caller, decision_class, request_id, state)
                           VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                        (key[0], key[1], key[2], key[3], Jsonb(initial)),
                    )
                cursor = await conn.execute(
                    """SELECT state FROM ai_decision_requests
                       WHERE tenant_id=%s AND caller=%s AND decision_class=%s AND request_id=%s
                       FOR UPDATE""",
                    key,
                )
                result = await cursor.fetchone()
                if result is None:
                    raise ReviewError("not_found")
                row = dict(result[0])
                if _stale(row):
                    expired = dict(row)
                    await conn.execute(
                        """DELETE FROM ai_decision_requests
                           WHERE tenant_id=%s AND caller=%s AND decision_class=%s AND request_id=%s""",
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
                    hydrated = await self._hydrate_attempt_state(
                        conn, tenant_id, caller, decision_class, request_id,
                    )
                    begun: list[int] = []
                    seen_attempts: set[int] = set()
                    for attempt in (expired.get("begun_attempts") or []) + (
                        (hydrated or {}).get("begun_attempts") or []
                    ):
                        number = int(attempt)
                        if number not in seen_attempts:
                            seen_attempts.add(number)
                            begun.append(number)
                    measurements = dict(expired.get("measurements") or {})
                    if hydrated:
                        measurements.update(hydrated.get("measurements") or {})
                    if "task_billing" in expired:
                        recovery["task_billing"] = expired["task_billing"]
                    recovery["begun_attempts"] = begun
                    recovery["measurements"] = measurements
                    if begun:
                        recovery["stage"] = "running"
                        recovery["attempts_started"] = max(
                            int(expired.get("attempts_started") or 0),
                            max(begun),
                        )
                        recovery["running_at"] = _now()
                    elif hydrated:
                        recovery.update(hydrated)
                    if (begun or measurements or hydrated) and expired.get("subject") is not None:
                        recovery["subject"] = expired["subject"]
                    await conn.execute(
                        """INSERT INTO ai_decision_requests
                           (tenant_id, caller, decision_class, request_id, state)
                           VALUES (%s,%s,%s,%s,%s)""",
                        (key[0], key[1], key[2], key[3], Jsonb(recovery)),
                    )
                    row = recovery
                yield row, conn
                await conn.execute(
                    """UPDATE ai_decision_requests SET state=%s, updated_at=now()
                       WHERE tenant_id=%s AND caller=%s AND decision_class=%s AND request_id=%s""",
                    (Jsonb(row), *key),
                )
        except psycopg.Error:
            raise ReviewError("unavailable") from None

    async def hourly_cost_usd(
        self, tenant_id: UUID, caller: str, decision_class: str, request_id: UUID,
    ) -> Decimal:
        """Sum measured hourly attempts for one decision without modifying its session."""
        import psycopg

        _validate_class(decision_class)
        key = self._session_key(tenant_id, caller, decision_class, request_id)
        try:
            async with await psycopg.AsyncConnection.connect(self.dsn, connect_timeout=2) as conn:
                await conn.execute("SET LOCAL statement_timeout = '10s'")
                await conn.execute("SELECT set_config('app.current_tenant_id',%s,true)", (key[0],))
                cursor = await conn.execute(
                    """SELECT COALESCE(SUM(cost_usd), 0)
                       FROM plane_ai_decision_attempts
                       WHERE tenant_id=%s AND caller=%s AND decision_class=%s AND request_id=%s
                         AND hourly_internal IS TRUE""",
                    key,
                )
                (cost,) = await cursor.fetchone()
                return cost
        except psycopg.Error:
            raise ReviewError("unavailable") from None

    async def read(
        self,
        tenant_id: UUID,
        caller: str,
        decision_class: str,
        request_id: UUID,
    ) -> dict[str, Any]:
        _validate_class(decision_class)
        async with self.transaction(tenant_id, caller, decision_class, request_id) as (row, _conn):
            return _read_row(row)

    async def prepare(
        self,
        tenant_id: UUID,
        caller: str,
        decision_class: str,
        request_id: UUID,
        *,
        input_fingerprint: str,
        subject: dict[str, Any],
    ) -> dict[str, Any]:
        _validate_class(decision_class)
        if not caller.strip():
            raise ReviewError("invalid_request")
        initial = {
            "stage": "prepared",
            "input_fingerprint": input_fingerprint,
            "caller": caller,
            "decision_class": decision_class,
            "subject": subject_metadata(subject),
            "attempts_started": 0,
            "begun_attempts": [],
            "measurements": {},
            "prepared_at": _now(),
        }
        result: dict[str, Any] | None = None
        async with self.transaction(
            tenant_id, caller, decision_class, request_id, initial=initial,
        ) as (row, _conn):
            stored = row.get("input_fingerprint")
            if stored is not None and stored != input_fingerprint:
                raise ReviewError("input_conflict")
            if row.get("stage") == "complete":
                result = _read_row(row)
            elif row.get("stage") == "running":
                if not row.get("measurements") and not (row.get("begun_attempts") or []):
                    raise ReviewError("conflict")
                result = {
                    "stage": "running",
                    "input_fingerprint": row["input_fingerprint"],
                    "attempts_started": row.get("attempts_started", 0),
                }
            else:
                if row.get("stage") != "prepared":
                    row.clear()
                    row.update(initial)
                if _task_id(row["subject"]) != _task_id(subject):
                    raise ReviewError("input_conflict")
                await _bind_task(_conn, tenant_id, caller, row)
                row["prepared_at"] = _now()
                result = {"stage": "prepared", "input_fingerprint": row["input_fingerprint"]}
        return result

    async def begin_attempt(
        self,
        tenant_id: UUID,
        caller: str,
        decision_class: str,
        request_id: UUID,
        *,
        attempt: int,
        platform_only: bool,
        hourly_internal: bool = False,
        customer_key: bool = False,
        model: str | None = None,
    ) -> dict[str, Any]:
        _validate_class(decision_class)
        if attempt not in (1, 2):
            raise ReviewError("invalid_request")
        _metering_flags(
            platform_only=platform_only,
            hourly_internal=hourly_internal,
            customer_key=customer_key,
        )
        if model is not None:
            ensure_model_cost_configuration(model)
        else:
            ensure_cost_configuration()
        async with self.transaction(tenant_id, caller, decision_class, request_id) as (row, _conn):
            if row.get("stage") not in ("prepared", "running"):
                raise ReviewError("conflict")
            begun = list(row.get("begun_attempts") or [])
            if attempt in begun:
                raise ReviewError("attempt_conflict")
            await _bind_task(_conn, tenant_id, caller, row)
            _check_task_metering(row, (platform_only, hourly_internal, customer_key))
            begun.append(attempt)
            row["begun_attempts"] = begun
            row["attempts_started"] = max(int(row.get("attempts_started") or 0), attempt)
            row["stage"] = "running"
            row["running_at"] = _now()
            row["last_begin_metering"] = {
                "platform_only": platform_only,
                "hourly_internal": hourly_internal,
                "customer_key": customer_key,
            }
            return {"accepted": True}

    async def measured(
        self,
        tenant_id: UUID,
        caller: str,
        decision_class: str,
        request_id: UUID,
        *,
        attempt: int,
        outcome: str,
        model: str,
        provider: str,
        input_tokens: int,
        output_tokens: int,
        platform_only: bool,
        hourly_internal: bool = False,
        customer_key: bool = False,
    ) -> dict[str, Any]:
        _validate_class(decision_class)
        if attempt not in (1, 2):
            raise ReviewError("invalid_request")
        if input_tokens < 0 or output_tokens < 0:
            raise ReviewError("invalid_request")
        metered = _metering_flags(
            platform_only=platform_only,
            hourly_internal=hourly_internal,
            customer_key=customer_key,
        )
        async with self.transaction(tenant_id, caller, decision_class, request_id) as (row, conn):
            if row.get("stage") != "running":
                raise ReviewError("conflict")
            begun = row.get("begun_attempts") or []
            if attempt not in begun:
                raise ReviewError("conflict")
            _check_task_metering(row, metered, failed_first=attempt == 1 and outcome != "complete")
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
                    and prior.get("platform_only") == metered[0]
                    and prior.get("hourly_internal") == metered[1]
                    and prior.get("customer_key") == metered[2]
                )
                if same:
                    return {
                        "cost_usd": str(prior["cost_usd"]),
                        "platform_only": prior["platform_only"],
                        "hourly_internal": prior["hourly_internal"],
                        "customer_key": prior["customer_key"],
                    }
                raise ReviewError("conflict")
            cost = compute_attempt_cost(
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                outcome=outcome,
            )
            task_id = _task_id(row.get("subject") or {})
            try:
                await self._insert_attempt(
                    conn,
                    tenant_id,
                    caller,
                    decision_class,
                    request_id,
                    attempt=attempt,
                    task_id=task_id,
                    outcome=outcome,
                    model=model,
                    provider=provider,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cost_usd=cost,
                    platform_only=metered[0],
                    hourly_internal=metered[1],
                    customer_key=metered[2],
                )
            except Exception as exc:
                import psycopg

                if isinstance(exc, psycopg.errors.UniqueViolation):
                    raise ReviewError("conflict") from None
                raise
            measured_row = {
                "outcome": outcome,
                "model": model,
                "provider": provider,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "platform_only": metered[0],
                "hourly_internal": metered[1],
                "customer_key": metered[2],
                "cost_usd": format_cost_usd(cost),
            }
            measurements[key] = measured_row
            row["measurements"] = measurements
            return {
                "cost_usd": format_cost_usd(cost),
                "platform_only": metered[0],
                "hourly_internal": metered[1],
                "customer_key": metered[2],
            }

    async def finish(
        self,
        tenant_id: UUID,
        caller: str,
        decision_class: str,
        request_id: UUID,
        *,
        status: str,
        reason: str | None,
        attempts: int,
        model_used: str | None,
        usage: dict[str, Any],
    ) -> dict[str, Any]:
        _validate_class(decision_class)
        async with self.transaction(tenant_id, caller, decision_class, request_id) as (row, conn):
            if row.get("stage") == "complete":
                return _read_row(row)
            if row.get("stage") not in ("prepared", "running"):
                raise ReviewError("conflict")
            begun = list(row.get("begun_attempts") or [])
            measurements = dict(row.get("measurements") or {})
            if any(str(attempt) not in measurements for attempt in begun):
                raise ReviewError("conflict")
            input_tokens = int(usage.get("input_tokens") or 0)
            output_tokens = int(usage.get("output_tokens") or 0)
            subject = row.get("subject") or {}
            task_id = _task_id(subject)
            customer_cost = Decimal(0)
            summary_platform_only = False
            summary_hourly_internal = False
            summary_customer_key = False
            for entry in measurements.values():
                if entry.get("platform_only"):
                    summary_platform_only = True
                    continue
                customer_cost += Decimal(str(entry["cost_usd"]))
                if entry.get("hourly_internal"):
                    summary_hourly_internal = True
                if entry.get("customer_key"):
                    summary_customer_key = True
            customer_cost = _quantize(customer_cost)
            await self._insert_decision_usage(
                conn,
                tenant_id,
                caller,
                decision_class,
                request_id,
                status=status,
                subject=subject,
                task_id=task_id,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_usd=customer_cost,
                platform_only=summary_platform_only,
                hourly_internal=summary_hourly_internal,
                customer_key=summary_customer_key,
            )
            for model, (billed_input, billed_output) in _customer_token_totals_by_model(
                measurements,
            ).items():
                if billed_input > 0 or billed_output > 0:
                    await self._insert_customer_token_usage(
                        conn,
                        tenant_id,
                        caller,
                        decision_class,
                        request_id,
                        subject=subject,
                        model=model,
                        input_tokens=billed_input,
                        output_tokens=billed_output,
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
                        "cost_usd": format_cost_usd(customer_cost),
                    },
                }
            )
            return _read_row(row)

    @staticmethod
    async def _hydrate_attempt_state(
        conn,
        tenant_id: UUID,
        caller: str,
        decision_class: str,
        request_id: UUID,
    ) -> dict[str, Any] | None:
        cursor = await conn.execute(
            """SELECT attempt, outcome, model, provider, input_tokens, output_tokens,
                      cost_usd, platform_only, hourly_internal, customer_key
               FROM plane_ai_decision_attempts
               WHERE tenant_id=%s AND caller=%s AND decision_class=%s AND request_id=%s
               ORDER BY attempt""",
            (str(tenant_id), caller, decision_class, request_id),
        )
        rows = await cursor.fetchall()
        if not rows:
            return None
        measurements: dict[str, Any] = {}
        begun: list[int] = []
        for (
            attempt,
            outcome,
            model,
            provider,
            inp,
            out,
            cost,
            platform_only,
            hourly_internal,
            customer_key,
        ) in rows:
            begun.append(int(attempt))
            measurements[str(attempt)] = {
                "outcome": outcome,
                "model": model,
                "provider": provider,
                "input_tokens": int(inp),
                "output_tokens": int(out),
                "platform_only": platform_only,
                "hourly_internal": hourly_internal,
                "customer_key": customer_key,
                "cost_usd": format_cost_usd(Decimal(str(cost))),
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
        caller: str,
        decision_class: str,
        request_id: UUID,
        *,
        attempt: int,
        task_id: UUID | None,
        outcome: str,
        model: str,
        provider: str,
        input_tokens: int,
        output_tokens: int,
        cost_usd: Decimal,
        platform_only: bool,
        hourly_internal: bool,
        customer_key: bool,
    ) -> None:
        await conn.execute(
            """INSERT INTO plane_ai_decision_attempts
               (tenant_id, caller, decision_class, request_id, attempt, task_id, outcome,
                model, provider, input_tokens, output_tokens, cost_usd, platform_only,
                hourly_internal, customer_key)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                str(tenant_id),
                caller,
                decision_class,
                request_id,
                attempt,
                task_id,
                outcome,
                model,
                provider,
                input_tokens,
                output_tokens,
                cost_usd,
                platform_only,
                hourly_internal,
                customer_key,
            ),
        )

    @staticmethod
    async def _insert_decision_usage(
        conn,
        tenant_id: UUID,
        caller: str,
        decision_class: str,
        request_id: UUID,
        *,
        status: str,
        subject: dict[str, Any],
        task_id: UUID | None,
        input_tokens: int,
        output_tokens: int,
        cost_usd: Decimal,
        platform_only: bool,
        hourly_internal: bool,
        customer_key: bool,
    ) -> None:
        organization_id = subject.get("organization_id")
        user_id = subject.get("user_id")
        await conn.execute(
            """INSERT INTO plane_ai_decision_usage
               (tenant_id, caller, decision_class, request_id, status, task_id,
                organization_id, user_id, input_tokens, output_tokens, cost_usd,
                platform_only, hourly_internal, customer_key)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (tenant_id, caller, decision_class, request_id) DO NOTHING""",
            (
                str(tenant_id),
                caller,
                decision_class,
                request_id,
                status,
                task_id,
                organization_id,
                user_id,
                input_tokens,
                output_tokens,
                cost_usd,
                platform_only,
                hourly_internal,
                customer_key,
            ),
        )

    @staticmethod
    async def _insert_customer_token_usage(
        conn,
        tenant_id: UUID,
        caller: str,
        decision_class: str,
        request_id: UUID,
        *,
        subject: dict[str, Any],
        model: str,
        input_tokens: int,
        output_tokens: int,
    ) -> None:
        user_id = subject.get("user_id")
        if user_id is None:
            raise ReviewError("invalid_request")
        operation = uuid5(
            NAMESPACE_URL,
            f"ai-decision:{tenant_id}:{caller}:{decision_class}:{request_id}:model:{model}",
        )
        await conn.execute(
            """INSERT INTO plane_ai_usage
               (tenant_id, id, user_id, model, input_tokens, output_tokens)
               VALUES (%s,%s,%s,%s,%s,%s)
               ON CONFLICT (tenant_id, id) DO NOTHING""",
            (str(tenant_id), operation, user_id, model, input_tokens, output_tokens),
        )