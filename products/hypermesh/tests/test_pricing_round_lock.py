"""Postgres advisory lock: the second caller is denied, and release clears pg_locks.

Session.commit() would return the connection to the pool. Unlock on a different
backend leaves the lock held. This test checks the connection out for the whole
round and proves it is gone after release.
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import create_engine, text

from hypermesh_service.persist import SqlPersistSession, pricing_round_lock_keys

_TENANT = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
_ROUND = "rt-lock-probe"


def _normalize(url: str) -> str:
    if url.startswith("postgresql+psycopg2://"):
        return "postgresql+psycopg://" + url.removeprefix("postgresql+psycopg2://")
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url.removeprefix("postgresql://")
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url.removeprefix("postgres://")
    return url


def _advisory_count(url: str, k1: int | None = None, k2: int | None = None) -> int:
    """pg_locks stores the int4 pair as unsigned oids. No keys counts every advisory lock."""

    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            if k1 is None:
                count = conn.execute(
                    text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'")
                ).scalar()
            else:
                count = conn.execute(
                    text(
                        """
                        SELECT count(*)
                        FROM pg_locks
                        WHERE locktype = 'advisory'
                          AND classid = :classid
                          AND objid = :objid
                          AND objsubid = 2
                        """
                    ),
                    {"classid": k1 & 0xFFFFFFFF, "objid": (k2 or 0) & 0xFFFFFFFF},
                ).scalar()
        return int(count or 0)
    finally:
        engine.dispose()


@pytest.fixture(scope="module")
def postgres_url() -> str:
    if os.environ.get("SKIP_TESTCONTAINERS", "").lower() in ("1", "true", "yes"):
        pytest.skip("SKIP_TESTCONTAINERS is set")
    try:
        import docker

        docker.from_env().ping()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Docker not available for testcontainers: {exc}")
    from testcontainers.postgres import PostgresContainer

    with PostgresContainer(
        "postgres:17.12-alpine@sha256:af0fdbc877fc571fd90e131fc083cd84b6ab35e2123a34192592c016cffb8428"
    ) as pg:
        yield _normalize(pg.get_connection_url())


class _UnlockResult:
    def __init__(self, value: bool) -> None:
        self.value = value

    def scalar(self) -> bool:
        return self.value


class _UnlockConn:
    def __init__(self, *, value: bool = False, error: Exception | None = None) -> None:
        self.value = value
        self.error = error
        self.invalidated = False
        self.closed = False
        self.committed = False

    def execute(self, statement, params=None):
        if self.error is not None:
            raise self.error
        return _UnlockResult(self.value)

    def invalidate(self) -> None:
        self.invalidated = True

    def close(self) -> None:
        self.closed = True

    def commit(self) -> None:
        self.committed = True


def test_failed_unlock_invalidates_the_connection() -> None:
    """A false or raising unlock must not close the connection back into the pool."""

    tenant = uuid.uuid4()
    session = SqlPersistSession(lambda: None)
    false_unlock = _UnlockConn(value=False)
    session._pricing_round_locks[(str(tenant), _ROUND)] = (false_unlock, 1, 2)
    session.release_pricing_round_lock(tenant, _ROUND)
    assert false_unlock.invalidated is True
    assert false_unlock.closed is False

    raising = _UnlockConn(error=RuntimeError("unlock failed"))
    session._pricing_round_locks[(str(tenant), _ROUND)] = (raising, 1, 2)
    session.release_pricing_round_lock(tenant, _ROUND)
    assert raising.invalidated is True
    assert raising.closed is False
    assert (str(tenant), _ROUND) not in session._pricing_round_locks


def test_pricing_round_lock_denies_the_second_caller_and_releases(postgres_url: str) -> None:
    first = SqlPersistSession.from_url(postgres_url)
    second = SqlPersistSession.from_url(postgres_url)
    k1, k2 = pricing_round_lock_keys(_TENANT, _ROUND)
    try:
        assert first.try_pricing_round_lock(_TENANT, _ROUND) is True
        assert _advisory_count(postgres_url, k1, k2) == 1
        # Pool churn. A leaked session lock would survive this and miss the unlock.
        with first._session_factory() as session:
            session.execute(text("SELECT 1"))
            session.commit()
        assert second.try_pricing_round_lock(_TENANT, _ROUND) is False
        assert _advisory_count(postgres_url, k1, k2) == 1
        first.release_pricing_round_lock(_TENANT, _ROUND)
        assert _advisory_count(postgres_url, k1, k2) == 0
        assert _advisory_count(postgres_url) == 0
        assert second.try_pricing_round_lock(_TENANT, _ROUND) is True
        second.release_pricing_round_lock(_TENANT, _ROUND)
        assert _advisory_count(postgres_url, k1, k2) == 0
        assert _advisory_count(postgres_url) == 0
    finally:
        first.release_pricing_round_lock(_TENANT, _ROUND)
        second.release_pricing_round_lock(_TENANT, _ROUND)
        first._engine.dispose()
        second._engine.dispose()
