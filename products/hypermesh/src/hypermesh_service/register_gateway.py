"""One-shot Plane owner registration for the production marketplace Gateway."""

import os
import re
import uuid
from datetime import UTC, datetime

from hypermesh_service.domain.models import (
    GatewayRecord,
    PlaneRole,
    gateway_secret_matches,
    gateway_secret_prefix,
    hash_gateway_secret,
)
from hypermesh_service.persist import SqlPersistSession
from hypermesh_service.platform_identity import FYBER_TEST_GATEWAY_ID, MARKETPLACE_TENANT_ID
from hypermesh_service.store import HypermeshStore

NAME = "fyber-production-gateway"


def register(store: HypermeshStore, credential: str) -> uuid.UUID:
    tenant = MARKETPLACE_TENANT_ID
    if (
        os.getenv("HYPERMESH_DEPLOYMENT_TIER") != "production"
        or os.getenv("MARKETPLACE_TENANT_ID") != str(tenant)
        or not re.fullmatch(r"hm_gw_[A-Za-z0-9_-]{32}", credential)
    ):
        raise ValueError("Expected production marketplace and Gateway credential")
    with store.tunnel_allocation_lock(tenant):
        store.reload_gateways(tenant)
        registry = store.gateways_for(tenant)
        fixture = registry.get(FYBER_TEST_GATEWAY_ID)
        if fixture and fixture.secret_hash and gateway_secret_matches(credential, fixture.secret_hash):
            raise ValueError("Credential already registered to TEST")
        existing = [row for row in registry.values() if row.id != FYBER_TEST_GATEWAY_ID]
        if existing:
            row = existing[0]
            if (
                len(existing) == 1
                and row.tenant_id == tenant
                and row.name == NAME
                and row.role == PlaneRole.GATEWAY
                and store.primary_gateway_id in (None, row.id)
                and row.secret_hash
                and gateway_secret_matches(credential, row.secret_hash)
            ):
                return row.id
            raise ValueError("Existing marketplace Gateway registration conflicts")
        if store.primary_gateway_id is not None:
            raise ValueError("Declared Gateway is missing")
        gateway_id = uuid.uuid4()
        registry[gateway_id] = GatewayRecord(
            id=gateway_id,
            tenant_id=tenant,
            name=NAME,
            secret_hash=hash_gateway_secret(credential),
            credential_prefix=gateway_secret_prefix(credential),
            created_at=datetime.now(UTC),
        )
        saved = store.gateway_by_secret(tenant, credential)
        if saved is None or saved.id != gateway_id:
            raise RuntimeError("Gateway registration did not persist")
        return gateway_id


def main() -> None:
    try:
        url = os.environ["DATABASE_URL"]
        if not url.startswith(("postgresql://", "postgresql+psycopg://", "postgresql+asyncpg://")):
            raise ValueError("Expected PostgreSQL")
        persist = SqlPersistSession.from_url(url, pool_size=2)
        try:
            gateway_id = register(HypermeshStore(persist), os.environ["HYPERMESH_GATEWAY_SERVICE_SECRET"])
        finally:
            persist.dispose()
    except Exception:
        raise SystemExit("Plane Gateway registration failed") from None
    print(f"Registered marketplace Gateway {gateway_id}")


if __name__ == "__main__":
    main()
