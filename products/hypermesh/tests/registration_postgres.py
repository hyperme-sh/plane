from __future__ import annotations

import os

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from testcontainers.postgres import PostgresContainer

from spanopticon_tests.fixtures.postgres import async_db_url, normalize_sync_sqlalchemy_url
from current_schema import create_current_schema


@pytest.fixture(scope="session")
def require_docker() -> None:
    if os.environ.get("SKIP_TESTCONTAINERS", "").lower() in ("1", "true", "yes"):
        pytest.fail("Native owner tests require Docker")
    try:
        import docker

        docker.from_env().ping()
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"Docker not available for testcontainers: {exc}")


@pytest.fixture(scope="session")
def postgres_container(require_docker: None):
    with PostgresContainer(
        "postgres:17.12-alpine@sha256:af0fdbc877fc571fd90e131fc083cd84b6ab35e2123a34192592c016cffb8428"
    ) as pg:
        yield pg


@pytest.fixture(scope="session")
def postgres_sync_url(request: pytest.FixtureRequest) -> str:
    if os.environ.get("PLANE_INTERNAL_OFFER_CONTRACT") == "1":
        return os.environ["TEST_DATABASE_URL"]
    container = request.getfixturevalue("postgres_container")
    return normalize_sync_sqlalchemy_url(container.get_connection_url())


@pytest.fixture(scope="session")
def migrated_postgres(postgres_sync_url: str) -> str:
    create_current_schema(postgres_sync_url)
    return postgres_sync_url


@pytest.fixture(scope="session")
def db_async_url(migrated_postgres: str) -> str:
    return async_db_url(migrated_postgres)


@pytest_asyncio.fixture
async def async_engine(db_async_url: str):
    engine = create_async_engine(db_async_url, echo=False)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def async_session(async_engine) -> AsyncSession:
    factory = async_sessionmaker(async_engine, expire_on_commit=False)
    async with factory() as session:
        yield session


def pytest_configure(config):
    config.addinivalue_line("markers", "integration: needs Docker (testcontainers)")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def validate_published_wire_contracts(monkeypatch):
    """Validate real Postgres publisher/outbox envelopes before insertion in e2e tests."""
    from controlplane_events import store
    from controlplane_events.contracts import validate_event_envelope
    original = store.envelope_params
    def checked(envelope):
        validate_event_envelope(envelope)
        return original(envelope)
    monkeypatch.setattr(store, 'envelope_params', checked)


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items):
    # Classify by actual fixture closure, including tests with indirect database
    # fixtures, before pytest's built-in marker selection executes.
    database_fixtures={'postgres_url','require_docker','postgres_container','postgres_sync_url','migrated_postgres','db_async_url'}
    for item in items:
        if database_fixtures.intersection(item.fixturenames):
            item.add_marker(pytest.mark.integration)
