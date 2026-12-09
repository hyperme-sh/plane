"""Stable platform identities, not physical host inventory."""
import os
import uuid

from controlplane_tenancy.marketplace import MARKETPLACE_TENANT_ID

FYBER_TEST_GATEWAY_ID = uuid.UUID("b0110000-8011-4000-8000-000000000001")


def configured_primary_gateway_id() -> uuid.UUID | None:
    raw = os.environ.get("HYPERMESH_PRIMARY_GATEWAY_ID")
    if raw is None:
        return None
    try:
        gateway_id = uuid.UUID(raw)
    except ValueError:
        raise ValueError("HYPERMESH_PRIMARY_GATEWAY_ID must be a canonical production Gateway UUID") from None
    if (
        str(gateway_id) != raw
        or gateway_id in (uuid.UUID(int=0), FYBER_TEST_GATEWAY_ID)
        or os.environ.get("HYPERMESH_DEPLOYMENT_TIER") != "production"
    ):
        raise ValueError("HYPERMESH_PRIMARY_GATEWAY_ID must be a canonical production Gateway UUID")
    return gateway_id
