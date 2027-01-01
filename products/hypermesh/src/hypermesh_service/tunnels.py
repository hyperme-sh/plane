"""WireGuard host-peer allocate / revoke. Spanopticon is the only assigner.

One WireGuard peer per HOST on a gateway, not per lease. The lease is a ticket
on that peer. Private keys stay off the event bus. Customers never get WG keys.
Host GET /agent/tunnel never includes a host private key. The host generates
its pair and POSTs only the public key. endpoint is the gateway public WG
host (HYPERMESH_WG_ENDPOINT), never the lab IP.
"""

from __future__ import annotations

import base64
from ipaddress import IPv4Network, ip_interface
import os
import re
import uuid
from datetime import UTC, datetime

from hypermesh_service.domain.models import (
    DEFAULT_WG_ENDPOINT,
    Tunnel,
    TunnelStatus,
    WG_OVERLAY_NET,
)
from hypermesh_service.store import HypermeshStore
from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID, configured_primary_gateway_id


def generate_wg_keypair() -> tuple[str, str]:
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

    key = X25519PrivateKey.generate()
    priv = key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    pub = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return (
        base64.b64encode(priv).decode("ascii"),
        base64.b64encode(pub).decode("ascii"),
    )


def registered_peer_public_key(device: object | None, tunnel: Tunnel) -> str | None:
    """Host public key already on the device or the tunnel. Never a private key."""

    candidates: list[object] = [tunnel.peer_public_key]
    if device is not None:
        candidates.append(getattr(device, "wg_public_key", None))
    for raw in candidates:
        text = str(raw).strip() if raw is not None else ""
        if text:
            return text
    return None


def wg_endpoint() -> str:
    raw = os.environ.get("HYPERMESH_WG_ENDPOINT", DEFAULT_WG_ENDPOINT).strip()
    return raw or DEFAULT_WG_ENDPOINT


def wg_overlay(configured: str | None = None) -> IPv4Network:
    try:
        overlay = IPv4Network(configured if configured is not None else os.environ.get("HYPERMESH_WG_OVERLAY", WG_OVERLAY_NET))
    except ValueError:
        raise ValueError("WireGuard overlay must be a private IPv4 /24") from None
    if overlay.prefixlen != 24 or not any(overlay.subnet_of(IPv4Network(parent))
                                          for parent in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        raise ValueError("WireGuard overlay must be a private IPv4 /24")
    return overlay


_WG_HOST_PORT = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}:51820")


def production_marketplace_wireguard_route() -> tuple[str, IPv4Network]:
    endpoint = os.environ.get("HYPERMESH_PRODUCTION_WG_ENDPOINT", "").strip()
    if not endpoint or endpoint == DEFAULT_WG_ENDPOINT or not _WG_HOST_PORT.fullmatch(endpoint):
        raise ValueError("HYPERMESH_PRODUCTION_WG_ENDPOINT must be set to a production WireGuard hostname:51820")
    raw_overlay = os.environ.get("HYPERMESH_PRODUCTION_WG_OVERLAY", "").strip()
    if not raw_overlay:
        raise ValueError("HYPERMESH_PRODUCTION_WG_OVERLAY must be set for production")
    try:
        overlay = wg_overlay(raw_overlay)
    except ValueError:
        raise ValueError("HYPERMESH_PRODUCTION_WG_OVERLAY must be a private IPv4 /24") from None
    if overlay.overlaps(IPv4Network(WG_OVERLAY_NET)):
        raise ValueError("HYPERMESH_PRODUCTION_WG_OVERLAY must not overlap the TEST overlay")
    return endpoint, overlay


def production_wireguard_route(tenant_id: uuid.UUID) -> tuple[str, IPv4Network] | None:
    if os.environ.get("HYPERMESH_DEPLOYMENT_TIER") == "production":
        if tenant_id == MARKETPLACE_TENANT_ID:
            configured_primary_gateway_id()
        return production_marketplace_wireguard_route()
    if tenant_id != MARKETPLACE_TENANT_ID or configured_primary_gateway_id() is None:
        return None
    return production_marketplace_wireguard_route()


def next_overlay_address(overlay: IPv4Network, used) -> str:
    occupied = {ip_interface(value).ip for value in used}
    for offset in range(2, 255):
        address = overlay.network_address + offset
        if address not in occupied:
            return f"{address}/32"
    raise ValueError("WireGuard address pool exhausted")


def require_peer_overlay(peer, overlay: IPv4Network):
    if str(overlay) != WG_OVERLAY_NET and (
        peer.allowed_ips != str(overlay) or ip_interface(peer.client_address).ip not in overlay
    ):
        raise ValueError("Existing Host tunnel belongs to a different overlay")


def host_peer_for(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    device_id: uuid.UUID,
    gateway_id: uuid.UUID | None,
) -> Tunnel | None:
    matches = [
        t
        for t in store.tunnels_for(tenant_id).values()
        if t.device_id == device_id
        and t.assigned_gateway_id == gateway_id
        and t.status is TunnelStatus.ALLOCATED
    ]
    if not matches:
        return None
    matches.sort(key=lambda tunnel: tunnel.created_at, reverse=True)
    return matches[0]


def allocate_tunnel(
    store: HypermeshStore,
    *,
    tenant_id: uuid.UUID,
    lease_id: uuid.UUID,
    device_id: uuid.UUID,
    reserved_hours: int | None = None,
) -> Tunnel:
    """Mint the host peer once. Later tickets reuse keys and client_address.

    reserved_hours is a lease ticket window, not a peer teardown. Do not set
    expires_at from it.
    """

    with store.tunnel_allocation_lock(tenant_id):
        del reserved_hours
        store.reload_gateways(tenant_id)
        gateway = store.default_gateway(tenant_id)
        gateway_id = gateway.id if gateway else None
        production_route = production_wireguard_route(tenant_id)
        endpoint, overlay = production_route or (wg_endpoint(), wg_overlay())
        gateway_key = gateway.wg_public_key if gateway else None
        if production_route and not gateway_key:
            raise ValueError("Gateway WireGuard public key is not registered")
        existing = host_peer_for(store, tenant_id, device_id, gateway_id)
        if existing is not None:
            require_peer_overlay(existing, overlay)
            if production_route and (existing.endpoint != endpoint or existing.server_public_key != gateway_key):
                raise ValueError("Existing Host tunnel belongs to a different WireGuard endpoint or identity")
            if existing.lease_id == lease_id and existing.expires_at is None:
                return existing
            reused = existing.model_copy(update={"lease_id": lease_id, "expires_at": None})
            store.tunnels_for(tenant_id)[reused.id] = reused
            return reused

        if not gateway_key:
            raise ValueError("Gateway WireGuard public key is not registered")
        tunnels = store.tunnels_for(tenant_id)
        if production_route and any(t.device_id == device_id and t.status is TunnelStatus.ALLOCATED
                                    for t in tunnels.values()):
            raise ValueError("Existing Host tunnel belongs to a different Gateway")
        device = store.devices_for(tenant_id).get(device_id)
        host_pub = getattr(device, "wg_public_key", None) if device is not None else None
        tunnel = Tunnel(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            lease_id=lease_id,
            device_id=device_id,
            status=TunnelStatus.ALLOCATED,
            endpoint=endpoint,
            server_public_key=gateway_key,
            peer_public_key=host_pub,
            peer_private_key=None,
            allowed_ips=str(overlay),
            client_address=next_overlay_address(overlay, (t.client_address for t in tunnels.values())),
            assigned_gateway_id=gateway_id,
            created_at=datetime.now(UTC),
            expires_at=None,
        )
        store.tunnels_for(tenant_id)[tunnel.id] = tunnel
        return tunnel


def allocate_lab_tunnel(
    store: HypermeshStore,
    *,
    tenant_id: uuid.UUID,
    lease_id: uuid.UUID,
    device_id: uuid.UUID,
) -> Tunnel:
    """Backward-compatible name. Allocates a real WG pair to the Fyber test gateway."""

    return allocate_tunnel(
        store,
        tenant_id=tenant_id,
        lease_id=lease_id,
        device_id=device_id,
    )


def _revoke(
    store: HypermeshStore, tenant_id: uuid.UUID, tunnel: Tunnel, *, actor: str, reason: str
) -> None:
    store.tunnels_for(tenant_id)[tunnel.id] = tunnel.model_copy(
        update={
            "status": TunnelStatus.REVOKED,
            "revoked_at": datetime.now(UTC),
            "revoked_by": actor,
            "revoke_reason": reason,
            "peer_private_key": None,
            "server_private_key": None,
        }
    )


def detach_lease_ticket(store: HypermeshStore, tenant_id: uuid.UUID, lease_id: uuid.UUID) -> None:
    """Lease ended. Host peer stays ALLOCATED. Keys and client_address stay.

    An idle host peer has no lease association. A later ticket can reuse it.
    """

    for tunnel in list(store.tunnels_for(tenant_id).values()):
        if tunnel.lease_id != lease_id or tunnel.status is TunnelStatus.REVOKED:
            continue
        store.tunnels_for(tenant_id)[tunnel.id] = tunnel.model_copy(
            update={"lease_id": None, "expires_at": None}
        )


def revoke_tunnels_for_lease(store: HypermeshStore, tenant_id: uuid.UUID, lease_id: uuid.UUID) -> None:
    """Lease stop does not drop the host peer. Detach the ticket only."""

    detach_lease_ticket(store, tenant_id, lease_id)


def revoke_tunnels_for_device(
    store: HypermeshStore, tenant_id: uuid.UUID, device_id: uuid.UUID, *, actor: str, reason: str
) -> None:
    """Host-level revoke (failed certification, device revoke, explicit teardown)."""

    for tunnel in list(store.tunnels_for(tenant_id).values()):
        if tunnel.device_id != device_id or tunnel.status is TunnelStatus.REVOKED:
            continue
        _revoke(store, tenant_id, tunnel, actor=actor, reason=reason)


def revoke_expired_tunnels(store: HypermeshStore, tenant_id: uuid.UUID, now: datetime | None = None) -> None:
    """Drop expired tickets and enqueue lease_stop. Do not kill host peers."""

    from hypermesh_service.leases import expire_due_tickets

    expire_due_tickets(store, tenant_id, now)
