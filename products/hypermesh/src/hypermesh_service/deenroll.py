"""Retire a host. Drop the device credential and the host peer.

Lease expiry keeps the standing WG peer. De-enroll is the host-level
teardown: AIuditor revokes the machine signing key and its credentials,
tickets go, lease_stop is enqueued, the peer is revoked.
"""

from __future__ import annotations

from datetime import UTC, datetime

import uuid

from fastapi import HTTPException

from hypermesh_service.domain.models import Device, SellState
from hypermesh_service.events import DEVICE_DEENROLLED_V1
from hypermesh_service.leases import fail_lease
from hypermesh_service.payment_client import PaymentClient
from hypermesh_service.transactional_events import write_transition
from hypermesh_service.store import HypermeshStore
from hypermesh_service.tunnels import revoke_tunnels_for_device



async def deenroll_device(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    device_id: uuid.UUID,
    *,
    payment: PaymentClient | None = None,
    drained_owner_close: bool = False,
    actor: str = "system:plane",
    reason: str = "device_deenrolled",
) -> Device:
    """Operator retire. Idempotent once the credential is already gone."""

    device = store.devices_for(tenant_id).get(device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found")

    if drained_owner_close and store.active_lease_on_device(tenant_id, device_id) is not None:
        raise HTTPException(409, "Owner closure is still draining existing leases")

    # Credential authorities first. If none can revoke, the host stays as it
    # was and the idempotent retry repeats the whole teardown. Once any
    # authority has revoked, the host is retired here too and the 503 asks for
    # a retry, which revokes again everywhere (archived hosts included).
    from hypermesh_service.machine_identity import RevocationPending, revoke_retired_host

    pending = None
    try:
        await revoke_retired_host(tenant_id, device_id)
    except RevocationPending as exc:
        if not exc.partial:
            raise
        pending = exc

    revoke_tunnels_for_device(store, tenant_id, device_id, actor=actor, reason=reason)
    live = store.active_lease_on_device(tenant_id, device_id)
    while live is not None:
        try:
            await fail_lease(
                store,
                tenant_id,
                live.id,
                reason="device_deenrolled",
                payment=payment,
            )
        except HTTPException as exc:
            if exc.status_code != 503:
                raise
            # Retire local credentials and scheduling even if settlement waits.
            pending = pending or exc
            break
        live = store.active_lease_on_device(tenant_id, device_id)

    revoke_tunnels_for_device(store, tenant_id, device_id, actor=actor, reason=reason)

    retired = device.model_copy(
        update={
            "enrolled": False,
            "archived_at": device.archived_at or datetime.now(UTC),
            "enroll_token_used_hash": None,
            "enroll_token_prefix": None,
            "device_secret_hash": None,
            "credential_prefix": None,
            "enroll_token_hash": None,
            "sell_state": SellState.OFF if drained_owner_close else SellState.PAUSED,
        }
    )
    already = not device.enrolled and device.device_secret_hash is None
    write_transition(store, "devices", retired)
    from hypermesh_service.enrollment_guard import (
        MarkerUpdateFailed,
        note_deenrollment,
        repair_after_deenrollment,
    )

    try:
        if not already:
            # A real retirement records one aggregate count.
            note_deenrollment(store, tenant_id)
        else:
            # A retry of an already-retired host only re-runs the lowering
            # when the marker is above 0, which repairs an earlier failure.
            repair_after_deenrollment(store, tenant_id)
    except MarkerUpdateFailed:
        # The host is retired, but a marker left above the real count would
        # block the next startup. Ask for a retry, which repairs it.
        raise HTTPException(
            status_code=503,
            detail="Host retired but the enrollment marker could not be updated; retry",
        ) from None
    if pending is not None:
        raise pending
    return retired
