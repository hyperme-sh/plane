"""Use the database provisioned by the infra plane-channel adapter."""
import os
import pytest
from sqlalchemy.engine import make_url

@pytest.fixture(scope="session")
def postgres_sync_url():
    value = os.environ["PLANE_CHANNEL_DATABASE_URL"]
    url = make_url(value)
    if url.host != "127.0.0.1" or not url.database.startswith("plane_channel_"):
        pytest.fail("Infra-owned isolated plane database required")
    return value
