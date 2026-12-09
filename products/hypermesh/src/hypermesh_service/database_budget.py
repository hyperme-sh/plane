"""Allocate a serving Plane replica's PostgreSQL connection budget."""

import os
import re
from dataclasses import dataclass

CONNECTION_BUDGET_ENV = "HYPERMESH_DB_CONNECTION_BUDGET"
DEFAULT_CONNECTION_BUDGET = 16
HTTP_CONNECTIONS_PER_REQUEST = 2  # Middleware session plus one handler-owned session.
HEARTBEAT_CONNECTIONS = 2  # LISTEN and serialized NOTIFY each own one socket.
ACCOUNTING_CONNECTIONS = 1
VIOLATION_CONNECTIONS = 1
INBOX_CONNECTIONS = 1
CAPACITY_CONNECTIONS = 1
METRICS_CONNECTIONS = 1
MIN_PRIMARY_CONNECTIONS = 3  # Offline sweep lock, self-use retry lock, and the owner query.


@dataclass(frozen=True)
class DatabaseBudget:
    primary: int
    http: int

    @property
    def http_requests(self) -> int:
        return self.http // HTTP_CONNECTIONS_PER_REQUEST


def connection_budget(*, billing: bool) -> DatabaseBudget:
    raw = os.environ.get(CONNECTION_BUDGET_ENV)
    if raw is None:
        if os.environ.get("HYPERMESH_DEPLOYMENT_TIER") == "production":
            raise ValueError(f"{CONNECTION_BUDGET_ENV} is required for production")
        raw = str(DEFAULT_CONNECTION_BUDGET)
    if not re.fullmatch(r"[1-9][0-9]{0,8}", raw):
        raise ValueError(f"{CONNECTION_BUDGET_ENV} must be a positive integer")
    reserved = HEARTBEAT_CONNECTIONS + ACCOUNTING_CONNECTIONS + VIOLATION_CONNECTIONS
    if billing:
        reserved += INBOX_CONNECTIONS
    if os.environ.get("HYPERMESH_SHARED_CAPACITY_DSN"):
        reserved += CAPACITY_CONNECTIONS
    if os.environ.get("METRICS_OUTBOX_PROBE") == "1":
        reserved += METRICS_CONNECTIONS
    minimum = reserved + MIN_PRIMARY_CONNECTIONS + HTTP_CONNECTIONS_PER_REQUEST
    spare = int(raw) - minimum
    if spare < 0:
        raise ValueError(f"{CONNECTION_BUDGET_ENV} must be at least {minimum}")
    primary_extra = spare // 2
    return DatabaseBudget(
        primary=MIN_PRIMARY_CONNECTIONS + primary_extra,
        http=HTTP_CONNECTIONS_PER_REQUEST + spare - primary_extra,
    )


def pool_options(size: int, *, timeout: int = 5) -> dict[str, int]:
    return {"pool_size": size, "max_overflow": 0, "pool_timeout": timeout}
