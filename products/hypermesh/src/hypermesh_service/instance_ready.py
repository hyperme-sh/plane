"""Smallest P2 instance-ready gate (SoT).

Chat completions stay on the Fyber gateway (`products/hypermesh-gateway`).
This plane is the broker: lease + tunnel + certified catalog digest.
`POST /renter/chat/completions` remains the always-409 stub.

Ready for a P2 ticket / gateway honor:

- lease ``active``
- tunnel applied (allocated + ack)
- catalog row certified with a non-empty digest
"""

from __future__ import annotations

from hypermesh_service.domain.models import LeaseStatus, TunnelStatus

LEASE_ACTIVE = LeaseStatus.ACTIVE.value
TUNNEL_ALLOCATED = TunnelStatus.ALLOCATED.value


def p2_instance_ready(
    *,
    lease_status: str,
    tunnel_ack_applied: bool,
    tunnel_status: str,
    catalog_certified: bool,
    catalog_file_hash: str | None,
) -> bool:
    """True only when P2 can issue/honor a chat ticket.

    Plane chat still returns 409. The gateway proxies to
    ``http://<client_address>:8080/v1/chat/completions``.
    """

    digest = (catalog_file_hash or "").strip()
    return (
        lease_status == LEASE_ACTIVE
        and bool(tunnel_ack_applied)
        and tunnel_status == TUNNEL_ALLOCATED
        and catalog_certified is True
        and bool(digest)
    )


def p2_instance_ready_from_views(
    *,
    lease: dict,
    tunnel: dict | None,
    catalog: dict,
) -> bool:
    """HTTP-visible views of the same gate (lease + agent tunnel + catalog).

    Host ``GET /agent/tunnel`` does not expose ``ack_applied``. Activate
    already requires ack, so an ``active`` lease is the applied signal.
    """

    if tunnel is None:
        return False
    if "ack_applied" in tunnel:
        ack = bool(tunnel.get("ack_applied"))
    else:
        ack = str(lease.get("status") or "") == LEASE_ACTIVE
    return p2_instance_ready(
        lease_status=str(lease.get("status") or ""),
        tunnel_ack_applied=ack,
        tunnel_status=str(tunnel.get("status") or ""),
        catalog_certified=bool(catalog.get("certified")),
        catalog_file_hash=catalog.get("file_hash"),
    )
