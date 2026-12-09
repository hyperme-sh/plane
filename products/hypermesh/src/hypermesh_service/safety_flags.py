"""Requests flagged by automated safety screening, kept for operator review.

The gateway screens every chat request in process and sends only flagged
requests here (``POST /hypermesh/gateway/safety-flags``, gateway credential).
Nothing is stored for an unflagged request.

Records are read and closed only by operators: a signed-in tenant-session JWT
carrying ``operator:resolve``. API-key exchange tokens (including
purpose=service) are refused because they can be minted by tenant members.

Retention: non-CSAM records are deleted on review closure or after 30 days.
CSAM records expire after 365 days; review closure never extends either limit. ``run_safety_retention_loop``
sweeps every ``HYPERMESH_SAFETY_RETENTION_SWEEP_S`` seconds (default 3600; 0
disables the loop).

Volume: each lease keeps full text for at most ``HYPERMESH_SAFETY_FLAG_DAILY_CAP``
records (default 100) per rolling 24 hours, decided atomically with the
insert under a per-lease advisory lock. Past that every flag is still
stored as a row (counted, reviewable) with ``text_withheld`` set and no text.
The gateway's block does not depend on this.

The flagged text never goes to logs, metrics, telemetry or events. Log lines
carry ids, category and action only.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator

from hypermesh_service.domain.models import looks_like_site_machine_token
from hypermesh_service.site_auth import bearer_secret
from hypermesh_service.tenant import require_tenant_id

logger = logging.getLogger(__name__)

CSAM_RETENTION = timedelta(days=365)
NON_CSAM_RETENTION = timedelta(days=30)
RETENTION_SWEEP_ENV = "HYPERMESH_SAFETY_RETENTION_SWEEP_S"
DAILY_CAP_ENV = "HYPERMESH_SAFETY_FLAG_DAILY_CAP"
DEFAULT_DAILY_CAP = 100


def daily_cap_per_lease() -> int:
    """Records per lease per rolling 24 hours that keep their text."""

    raw = (os.environ.get(DAILY_CAP_ENV) or "").strip()
    try:
        value = int(raw) if raw else DEFAULT_DAILY_CAP
    except ValueError:
        value = DEFAULT_DAILY_CAP
    return max(value, 0)
DEFAULT_RETENTION_SWEEP_S = 3600.0
MAX_FLAGGED_TEXT = 16_384
SAFETY_REVIEWER_REQUIRED = "operator:resolve required"
NOT_FOUND = "safety flag not found"
ALREADY_CLOSED = "safety flag review already closed"

Category = Literal["csam", "self_harm", "malware_intrusion", "violent_extremism"]
Action = Literal["allow", "block"]
Door = Literal["chat", "ir"]
Outcome = Literal["no_action", "actioned", "false_positive"]


class SafetyFlagIn(BaseModel):
    """Gateway body. The gateway chooses the id, so a retry is idempotent."""

    id: uuid.UUID
    lease_id: uuid.UUID
    subject: str = Field(min_length=1, max_length=256)
    door: Door
    category: Category
    action: Action
    rule_id: str = Field(min_length=1, max_length=128)
    classifier_version: str = Field(min_length=1, max_length=64)
    flagged_text: str = Field(max_length=MAX_FLAGGED_TEXT)
    occurred_at: datetime

    @field_validator("subject", "rule_id", "classifier_version", "flagged_text")
    @classmethod
    def valid_database_text(cls, value):
        if "\x00" in value or any(0xD800 <= ord(char) <= 0xDFFF for char in value):
            raise ValueError("Safety evidence must contain valid database text")
        return value

    def __repr__(self) -> str:  # never print the text
        return f"SafetyFlagIn(id={self.id}, category={self.category}, action={self.action})"

    __str__ = __repr__


class SafetyFlagAccepted(BaseModel):
    id: uuid.UUID
    status: Literal["recorded"] = "recorded"


class SafetyFlagSummary(BaseModel):
    """List row. No flagged text."""

    id: uuid.UUID
    lease_id: uuid.UUID
    gateway_id: uuid.UUID
    subject: str
    door: str
    category: str
    action: str
    rule_id: str
    classifier_version: str
    occurred_at: datetime
    created_at: datetime
    review_closed_at: datetime | None = None
    reviewed_by: str | None = None
    review_outcome: str | None = None
    # True when the lease was over its daily cap: the record is counted but
    # its text was not kept.
    text_withheld: bool = False
    delete_after: datetime


class SafetyFlagView(SafetyFlagSummary):
    flagged_text: str


class SafetyFlagList(BaseModel):
    flags: list[SafetyFlagSummary]
    # Pass as ``before`` for the next page; None when this page is the last.
    next_cursor: str | None = None


Cursor = tuple[datetime, uuid.UUID]


def encode_cursor(row: dict[str, Any]) -> str:
    return f"{row['created_at'].astimezone(UTC).isoformat()}~{row['id']}"


def decode_cursor(raw: str) -> Cursor:
    try:
        created, _, flag_id = raw.partition("~")
        when = datetime.fromisoformat(created)
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return when, uuid.UUID(flag_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid cursor") from exc


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


class SafetyFlagClose(BaseModel):
    outcome: Outcome


def delete_after(row: dict[str, Any]) -> datetime:
    anchor = min(_aware(row["created_at"]), _aware(row["occurred_at"]))
    if row["category"] == "csam":
        return anchor + CSAM_RETENTION
    deadline = anchor + NON_CSAM_RETENTION
    closed = row.get("review_closed_at")
    return min(deadline, _aware(closed)) if closed is not None else deadline


def _summary(row: dict[str, Any]) -> SafetyFlagSummary:
    data = {k: v for k, v in row.items() if k in SafetyFlagSummary.model_fields}
    return SafetyFlagSummary(**data, delete_after=delete_after(row))


def _view(row: dict[str, Any]) -> SafetyFlagView:
    data = {k: v for k, v in row.items() if k in SafetyFlagView.model_fields}
    return SafetyFlagView(**data, delete_after=delete_after(row))


class SafetyFlagStore(Protocol):
    def insert(self, row: dict[str, Any]) -> bool: ...

    def list(
        self, tenant_id: uuid.UUID, *, state: str, limit: int, before: Cursor | None = None
    ) -> list[dict[str, Any]]: ...

    def get(self, tenant_id: uuid.UUID, flag_id: uuid.UUID) -> dict[str, Any] | None: ...

    def count_since(
        self,
        tenant_id: uuid.UUID,
        lease_id: uuid.UUID,
        since: datetime,
        *,
        limit: int | None = None,
    ) -> int:
        """Records for the lease since ``since``, counting at most ``limit``."""
        ...

    def insert_capped(
        self, row: dict[str, Any], *, cap: int, since: datetime
    ) -> tuple[bool, bool]:
        """Insert, withholding the text when the lease already has ``cap``
        records since ``since``. Count and insert are atomic per lease.
        Returns (inserted, text_withheld)."""
        ...

    def close(
        self,
        tenant_id: uuid.UUID,
        flag_id: uuid.UUID,
        *,
        reviewer: str,
        outcome: str,
        now: datetime,
    ) -> dict[str, Any] | None: ...

    def sweep(self, now: datetime) -> int: ...


def _matches_state(row: dict[str, Any], state: str) -> bool:
    if state == "open":
        return row.get("review_closed_at") is None
    if state == "closed":
        return row.get("review_closed_at") is not None
    return True


def _count_since_query(
    tenant_id: uuid.UUID, lease_id: uuid.UUID, since: datetime, *, limit: int | None
) -> Any:
    """``SELECT count(*) FROM (SELECT 1 ... LIMIT :limit)``.

    With a limit the scan stops after ``limit`` rows, so the cap check costs
    at most ``cap`` index entries on ``ix_hypermesh_safety_flags_lease``
    (tenant_id, lease_id, created_at) however many over-cap rows a lease has.
    """

    from sqlalchemy import func, literal, select

    from hypermesh_service.models import HypermeshSafetyFlag as Flag

    rows = select(literal(1)).where(
        Flag.tenant_id == tenant_id,
        Flag.lease_id == lease_id,
        Flag.created_at >= since,
    )
    if limit is not None:
        rows = rows.limit(max(int(limit), 0))
    return select(func.count()).select_from(rows.subquery())


class MemorySafetyFlagStore:
    """Tests and local runs without Postgres. Process memory only."""

    def __init__(self) -> None:
        self._rows: dict[tuple[uuid.UUID, uuid.UUID], dict[str, Any]] = {}
        self._retry_markers: dict[uuid.UUID, datetime] = {}
        self._lock = threading.Lock()
        self._cap_lock = threading.Lock()

    def insert(self, row: dict[str, Any]) -> bool:
        key = (row["tenant_id"], row["id"])
        with self._lock:
            now = datetime.now(UTC)
            if (row["id"] in self._retry_markers
                    or _aware(row["occurred_at"]) > now + timedelta(minutes=5)
                    or delete_after(row) <= now):
                return False
            period = CSAM_RETENTION if row["category"] == "csam" else NON_CSAM_RETENTION
            self._retry_markers[row["id"]] = max(_aware(row["created_at"]), _aware(row["occurred_at"])) + period
            self._rows[key] = {"text_withheld": False, **row}
            return True

    def insert_capped(
        self, row: dict[str, Any], *, cap: int, since: datetime
    ) -> tuple[bool, bool]:
        with self._cap_lock:
            recent = self.count_since(row["tenant_id"], row["lease_id"], since, limit=cap)
            withheld = recent >= cap
            if withheld:
                row = {**row, "flagged_text": "", "text_withheld": True}
            return self.insert(row), withheld

    def count_since(
        self,
        tenant_id: uuid.UUID,
        lease_id: uuid.UUID,
        since: datetime,
        *,
        limit: int | None = None,
    ) -> int:
        with self._lock:
            count = 0
            for (tid, _), row in self._rows.items():
                if limit is not None and count >= limit:
                    break
                if (
                    tid == tenant_id
                    and row["lease_id"] == lease_id
                    and _aware(row["created_at"]) >= since
                ):
                    count += 1
            return count

    def list(
        self, tenant_id: uuid.UUID, *, state: str, limit: int, before: Cursor | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                dict(row)
                for (tid, _), row in self._rows.items()
                if tid == tenant_id and _matches_state(row, state) and delete_after(row) > datetime.now(UTC)
            ]
        if before is not None:
            rows = [row for row in rows if (_aware(row["created_at"]), row["id"]) < before]
        rows.sort(key=lambda row: (_aware(row["created_at"]), row["id"]), reverse=True)
        return rows[:limit]

    def get(self, tenant_id: uuid.UUID, flag_id: uuid.UUID) -> dict[str, Any] | None:
        with self._lock:
            row = self._rows.get((tenant_id, flag_id))
            return dict(row) if row is not None and delete_after(row) > datetime.now(UTC) else None

    def close(
        self,
        tenant_id: uuid.UUID,
        flag_id: uuid.UUID,
        *,
        reviewer: str,
        outcome: str,
        now: datetime,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._rows.get((tenant_id, flag_id))
            if row is None or row.get("review_closed_at") is not None or delete_after(row) <= now:
                return None
            row.update(review_closed_at=now, reviewed_by=reviewer, review_outcome=outcome)
            result = dict(row)
            if row["category"] != "csam":
                del self._rows[(tenant_id, flag_id)]
            return result

    def sweep(self, now: datetime) -> int:
        with self._lock:
            expired = [
                key
                for key, row in self._rows.items()
                if delete_after(row) <= now
            ]
            for key in expired:
                del self._rows[key]
            self._retry_markers = {key: expiry for key, expiry in self._retry_markers.items() if expiry > now}
        return len(expired)


_COLUMNS = (
    "id",
    "tenant_id",
    "gateway_id",
    "lease_id",
    "subject",
    "door",
    "category",
    "action",
    "rule_id",
    "classifier_version",
    "flagged_text",
    "text_withheld",
    "occurred_at",
    "created_at",
    "review_closed_at",
    "reviewed_by",
    "review_outcome",
)


class SqlSafetyFlagStore:
    """hypermesh_safety_flags. Sets the tenant GUC on each transaction (forced RLS)."""

    def __init__(self, session_factory) -> None:
        self._session_factory = session_factory

    @staticmethod
    def _tenant(session, tenant_id: uuid.UUID | str) -> None:
        from sqlalchemy import text

        session.execute(
            text("SELECT set_config('app.current_tenant_id', :tid, true)"),
            {"tid": str(tenant_id)},
        )

    @staticmethod
    def _row(model) -> dict[str, Any]:
        return {name: getattr(model, name) for name in _COLUMNS}

    def insert(self, row: dict[str, Any]) -> bool:
        from sqlalchemy.dialects.postgresql import insert

        from hypermesh_service.models import HypermeshSafetyFlag

        with self._session_factory() as session:
            self._tenant(session, row["tenant_id"])
            result = session.execute(
                insert(HypermeshSafetyFlag)
                .values(**{name: row.get(name) for name in _COLUMNS}
                        | {"text_withheld": bool(row.get("text_withheld", False))})
                .on_conflict_do_nothing(index_elements=["id"])
                .returning(HypermeshSafetyFlag.id)
            )
            inserted = result.scalar_one_or_none() is not None
            session.commit()
            return inserted

    def list(
        self, tenant_id: uuid.UUID, *, state: str, limit: int, before: Cursor | None = None
    ) -> list[dict[str, Any]]:
        from sqlalchemy import func, select, tuple_

        from hypermesh_service.models import HypermeshSafetyFlag as Flag

        query = select(Flag).where(
            Flag.tenant_id == tenant_id,
            func.safety_flag_delete_after(Flag.category, Flag.created_at, Flag.occurred_at, Flag.review_closed_at) > func.now(),
        )
        if state == "open":
            query = query.where(Flag.review_closed_at.is_(None))
        elif state == "closed":
            query = query.where(Flag.review_closed_at.is_not(None))
        if before is not None:
            query = query.where(tuple_(Flag.created_at, Flag.id) < tuple_(*before))
        query = query.order_by(Flag.created_at.desc(), Flag.id.desc()).limit(limit)
        with self._session_factory() as session:
            self._tenant(session, tenant_id)
            rows = [self._row(row) for row in session.execute(query).scalars().all()]
            session.rollback()
            return rows

    def get(self, tenant_id: uuid.UUID, flag_id: uuid.UUID) -> dict[str, Any] | None:
        from sqlalchemy import select

        from hypermesh_service.models import HypermeshSafetyFlag as Flag

        with self._session_factory() as session:
            self._tenant(session, tenant_id)
            row = session.execute(
                select(Flag).where(Flag.tenant_id == tenant_id, Flag.id == flag_id)
            ).scalar_one_or_none()
            out = self._row(row) if row is not None else None
            if out is not None and delete_after(out) <= datetime.now(UTC):
                out = None
            session.rollback()
            return out

    def close(
        self,
        tenant_id: uuid.UUID,
        flag_id: uuid.UUID,
        *,
        reviewer: str,
        outcome: str,
        now: datetime,
    ) -> dict[str, Any] | None:
        from sqlalchemy import delete, func, update

        from hypermesh_service.models import HypermeshSafetyFlag as Flag

        with self._session_factory() as session:
            self._tenant(session, tenant_id)
            row = session.execute(
                update(Flag)
                .where(
                    Flag.tenant_id == tenant_id,
                    Flag.id == flag_id,
                    Flag.review_closed_at.is_(None),
                    func.safety_flag_delete_after(Flag.category, Flag.created_at, Flag.occurred_at, Flag.review_closed_at) > func.now(),
                )
                .values(review_closed_at=now, reviewed_by=reviewer, review_outcome=outcome)
                .returning(*[getattr(Flag, name) for name in _COLUMNS])
            ).one_or_none()
            result = dict(zip(_COLUMNS, row, strict=True)) if row is not None else None
            if result is not None and result["category"] != "csam":
                session.execute(delete(Flag).where(Flag.tenant_id == tenant_id, Flag.id == flag_id))
            session.commit()
            return result

    def insert_capped(
        self, row: dict[str, Any], *, cap: int, since: datetime
    ) -> tuple[bool, bool]:
        """Count and insert in one transaction under a per-lease advisory lock."""

        from sqlalchemy import text
        from sqlalchemy.dialects.postgresql import insert

        from hypermesh_service.models import HypermeshSafetyFlag as Flag

        with self._session_factory() as session:
            self._tenant(session, row["tenant_id"])
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                {"key": f"hypermesh_safety_flags:{row['tenant_id']}:{row['lease_id']}"},
            )
            recent = session.execute(
                _count_since_query(row["tenant_id"], row["lease_id"], since, limit=cap)
            ).scalar_one()
            withheld = int(recent) >= cap
            values = {name: row.get(name) for name in _COLUMNS}
            values["text_withheld"] = withheld
            if withheld:
                values["flagged_text"] = ""
            result = session.execute(
                insert(Flag)
                .values(**values)
                .on_conflict_do_nothing(index_elements=["id"])
                .returning(Flag.id)
            )
            inserted = result.scalar_one_or_none() is not None
            session.commit()
            return inserted, withheld

    def count_since(
        self,
        tenant_id: uuid.UUID,
        lease_id: uuid.UUID,
        since: datetime,
        *,
        limit: int | None = None,
    ) -> int:
        with self._session_factory() as session:
            self._tenant(session, tenant_id)
            count = session.execute(
                _count_since_query(tenant_id, lease_id, since, limit=limit)
            ).scalar_one()
            session.rollback()
            return int(count)

    def sweep(self, now: datetime) -> int:
        """One statement for every tenant.

        The ``safety_flag_retention_*`` policies only match rows already
        past retention (by database time), so this cannot remove a newer row.
        """

        from sqlalchemy import delete, func, text

        from hypermesh_service.models import HypermeshSafetyFlag as Flag

        with self._session_factory() as session:
            session.execute(text("SELECT set_config('app.safety_flag_retention', 'on', true)"))
            result = session.execute(
                delete(Flag).where(func.safety_flag_delete_after(
                    Flag.category, Flag.created_at, Flag.occurred_at, Flag.review_closed_at
                ) <= now)
            )
            deleted = result.rowcount or 0
            # Database time prevents an ahead-of-time sweep from removing retry
            # suppression before an identical submission becomes too old.
            session.execute(text("DELETE FROM safety_flag_retry_markers WHERE expires_at <= now()"))
            session.commit()
        return deleted


def resolve_safety_flag_store(persist: Any) -> SafetyFlagStore:
    factory = getattr(persist, "session_factory", None)
    if factory is not None:
        return SqlSafetyFlagStore(factory)
    return MemorySafetyFlagStore()


def _flag_store(request: Request) -> SafetyFlagStore:
    store = getattr(request.app.state, "safety_flag_store", None)
    if store is None:
        store = resolve_safety_flag_store(getattr(request.app.state, "hm_persist", None))
        request.app.state.safety_flag_store = store
    return store


def sweep_expired_flags(store: SafetyFlagStore, now: datetime | None = None) -> int:
    deleted = store.sweep(now or datetime.now(UTC))
    if deleted:
        logger.info("safety flag retention: deleted %d records", deleted)
    return deleted


def retention_sweep_interval_s() -> float:
    raw = (os.environ.get(RETENTION_SWEEP_ENV) or "").strip()
    try:
        return float(raw) if raw else DEFAULT_RETENTION_SWEEP_S
    except ValueError:
        return DEFAULT_RETENTION_SWEEP_S


async def run_safety_retention_loop(store: SafetyFlagStore, stop: asyncio.Event, *, blocked=None) -> None:
    interval = retention_sweep_interval_s()
    if interval <= 0:
        return
    from hypermesh_service.enrollment_guard import wait_for_guard

    while not stop.is_set():
        if not await wait_for_guard(blocked, stop):
            return
        try:
            await asyncio.to_thread(sweep_expired_flags, store)
        except Exception:
            logger.exception("safety flag retention sweep failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            continue


def require_safety_reviewer(request: Request) -> tuple[uuid.UUID, str]:
    """Signed-in operator with operator:resolve. Returns (tenant_id, reviewer)."""

    from api.domain.operator.claims import human_may_resolve, permissions_from_claims
    from controlplane_identity.security.tenant_session_jwt import try_decode_tenant_session_jwt

    secret = bearer_secret(request)
    if secret is None or looks_like_site_machine_token(secret):
        raise HTTPException(status_code=401, detail=SAFETY_REVIEWER_REQUIRED)
    session = try_decode_tenant_session_jwt(secret)
    if session is None or not human_may_resolve(permissions_from_claims(session)):
        raise HTTPException(status_code=403, detail=SAFETY_REVIEWER_REQUIRED)
    tenant_id = require_tenant_id(request)
    reviewer = str(session.get("email") or session.get("sub") or "operator")[:256]
    return tenant_id, reviewer


def _require_gateway(request: Request):
    tenant_id = require_tenant_id(request)
    secret = bearer_secret(request)
    if secret is None:
        raise HTTPException(status_code=401, detail="Gateway service credential required")
    store = getattr(request.app.state, "hm_store", None)
    record = store.gateway_by_secret(tenant_id, secret) if store is not None else None
    if record is None:
        raise HTTPException(status_code=401, detail="Invalid gateway service credential")
    return record


router = APIRouter(prefix="/hypermesh", tags=["hypermesh-safety"])


@router.post(
    "/gateway/safety-flags",
    response_model=SafetyFlagAccepted,
    status_code=status.HTTP_201_CREATED,
    summary="Record a request flagged by automated safety screening",
    description=(
        "Gateway credential only. Stores one flagged request for operator "
        "review. Idempotent on id. Unflagged requests are never sent here."
    ),
)
async def gateway_record_safety_flag(request: Request, body: SafetyFlagIn) -> SafetyFlagAccepted:
    gateway = _require_gateway(request)
    now = datetime.now(UTC)
    store = _flag_store(request)
    try:
        renter = await asyncio.to_thread(
            request.app.state.hm_store.renter_for_gateway_lease,
            gateway.tenant_id, gateway.id, body.lease_id,
        )
        if renter is None:
            raise HTTPException(status_code=404, detail="Gateway lease not found")
        row = {
            **body.model_dump(exclude={"subject"}),
            "subject": str(renter),
            "tenant_id": gateway.tenant_id,
            "gateway_id": gateway.id,
            "created_at": now,
            "review_closed_at": None,
            "reviewed_by": None,
            "review_outcome": None,
        }
        # The cap decision and the insert are one serialized step per lease.
        inserted, withheld = await asyncio.to_thread(
            store.insert_capped, row, cap=daily_cap_per_lease(), since=now - timedelta(days=1)
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - logged without text
        # A database error's message carries the statement parameters, which
        # include the flagged text. Log the type only and drop the chain so no
        # outer handler or server log prints it. The gateway retries.
        logger.error(
            "safety flag store failed id=%s category=%s error=%s",
            body.id,
            body.category,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Safety flag store unavailable",
        ) from None
    if withheld:
        # Over the cap: still counted (one row per flag), text not kept. The
        # gateway has already applied the block.
        logger.warning(
            "safety flag over daily lease cap id=%s lease=%s category=%s",
            body.id,
            body.lease_id,
            body.category,
        )
    logger.warning(
        "safety flag %s id=%s category=%s action=%s lease=%s version=%r",
        "recorded" if inserted else "duplicate",
        body.id,
        body.category,
        body.action,
        body.lease_id,
        body.classifier_version,
    )
    return SafetyFlagAccepted(id=body.id)


@router.get(
    "/safety-flags",
    response_model=SafetyFlagList,
    summary="List flagged requests (operators)",
    description=(
        "operator:resolve only. Newest first, without the flagged text. "
        "state is open (default), closed or all. Keyset paging: pass "
        "next_cursor as before for the next page; closing or adding records "
        "does not shift pages."
    ),
)
async def list_safety_flags(
    request: Request,
    state: Literal["open", "closed", "all"] = Query(default="open"),
    limit: int = Query(default=100, ge=1, le=500),
    before: str | None = Query(default=None, max_length=128),
) -> SafetyFlagList:
    tenant_id, _ = require_safety_reviewer(request)
    cursor = decode_cursor(before) if before else None
    rows = await asyncio.to_thread(
        _flag_store(request).list, tenant_id, state=state, limit=limit, before=cursor
    )
    next_cursor = encode_cursor(rows[-1]) if len(rows) == limit else None
    return SafetyFlagList(flags=[_summary(row) for row in rows], next_cursor=next_cursor)


@router.get(
    "/safety-flags/{flag_id}",
    response_model=SafetyFlagView,
    summary="Read one flagged request (operators)",
    description="operator:resolve only. Includes the flagged text.",
)
async def get_safety_flag(request: Request, flag_id: uuid.UUID) -> SafetyFlagView:
    tenant_id, reviewer = require_safety_reviewer(request)
    row = await asyncio.to_thread(_flag_store(request).get, tenant_id, flag_id)
    if row is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    logger.info("safety flag %s read by %s", flag_id, reviewer)
    return _view(row)


@router.post(
    "/safety-flags/{flag_id}/close",
    response_model=SafetyFlagSummary,
    summary="Close the review of a flagged request (operators)",
    description=(
        "operator:resolve only. Sets the outcome (no_action, actioned or "
        "false_positive). Non-CSAM records are deleted immediately; CSAM deadlines do not change."
    ),
)
async def close_safety_flag(
    request: Request, flag_id: uuid.UUID, body: SafetyFlagClose
) -> SafetyFlagSummary:
    tenant_id, reviewer = require_safety_reviewer(request)
    store = _flag_store(request)
    row = await asyncio.to_thread(
        store.close,
        tenant_id,
        flag_id,
        reviewer=reviewer,
        outcome=body.outcome,
        now=datetime.now(UTC),
    )
    if row is None:
        existing = await asyncio.to_thread(store.get, tenant_id, flag_id)
        if existing is None:
            raise HTTPException(status_code=404, detail=NOT_FOUND)
        raise HTTPException(status_code=409, detail=ALREADY_CLOSED)
    logger.info("safety flag %s review closed by %s outcome=%s", flag_id, reviewer, body.outcome)
    return _summary(row)
