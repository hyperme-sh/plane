"""One-shot Plane owner registration for the production marketplace Gateway."""

import os
import re
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hypermesh_service.store import HypermeshStore

NAME = "fyber-production-gateway"


class InvalidSetting(ValueError):
    """Only the setting name may appear in the job log."""


def validate_settings(credential: str) -> None:
    if os.getenv("HYPERMESH_DEPLOYMENT_TIER") != "production":
        raise InvalidSetting("HYPERMESH_DEPLOYMENT_TIER")
    # The tenancy module parses the UUID on import.
    try:
        uuid.UUID(os.getenv("MARKETPLACE_TENANT_ID", ""))
    except ValueError:
        raise InvalidSetting("MARKETPLACE_TENANT_ID") from None
    from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID

    if os.getenv("MARKETPLACE_TENANT_ID") != str(MARKETPLACE_TENANT_ID):
        raise InvalidSetting("MARKETPLACE_TENANT_ID")
    if not re.fullmatch(r"hm_gw_[A-Za-z0-9_-]{32}", credential):
        raise InvalidSetting("HYPERMESH_GATEWAY_SERVICE_SECRET")
    try:
        from hypermesh_service.platform_identity import configured_primary_gateway_id

        configured_primary_gateway_id()
    except ValueError:
        raise InvalidSetting("HYPERMESH_PRIMARY_GATEWAY_ID") from None


def register(store: "HypermeshStore", credential: str) -> uuid.UUID:
    validate_settings(credential)
    from hypermesh_service.domain.models import (
        GatewayRecord,
        PlaneRole,
        gateway_secret_matches,
        gateway_secret_prefix,
        hash_gateway_secret,
    )
    from hypermesh_service.platform_identity import (
        FYBER_TEST_GATEWAY_ID,
        MARKETPLACE_TENANT_ID,
        configured_primary_gateway_id,
    )

    tenant = MARKETPLACE_TENANT_ID
    with store.tunnel_allocation_lock(tenant):
        store.reload_gateways(tenant)
        registry = store.gateways_for(tenant)
        fixture = registry.get(FYBER_TEST_GATEWAY_ID)
        if fixture and fixture.secret_hash and gateway_secret_matches(credential, fixture.secret_hash):
            raise ValueError("Credential already registered to TEST")
        gateway_id = configured_primary_gateway_id()
        existing = [row for row in registry.values() if row.id != FYBER_TEST_GATEWAY_ID]
        if existing:
            row = existing[0]
            if (
                len(existing) == 1
                and row.id == gateway_id
                and row.tenant_id == tenant
                and row.name == NAME
                and row.role == PlaneRole.GATEWAY
                and row.secret_hash
                and gateway_secret_matches(credential, row.secret_hash)
            ):
                return row.id
            raise ValueError("Existing marketplace Gateway registration conflicts")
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
        url = os.getenv("DATABASE_URL", "")
        if not url.startswith(("postgresql://", "postgresql+psycopg://", "postgresql+asyncpg://")):
            raise InvalidSetting("DATABASE_URL")
        credential = os.getenv("HYPERMESH_GATEWAY_SERVICE_SECRET", "")
        validate_settings(credential)
        from hypermesh_service.persist import SqlPersistSession
        from hypermesh_service.store import HypermeshStore

        persist = SqlPersistSession.from_url(url, pool_size=2)
        try:
            gateway_id = register(HypermeshStore(persist), credential)
        finally:
            persist.dispose()
    except InvalidSetting as exc:
        raise SystemExit(f"Missing or invalid {exc}") from None
    except Exception:
        raise SystemExit("Plane Gateway registration failed") from None
    print(f"Registered marketplace Gateway {gateway_id}")


if __name__ == "__main__":
    main()
