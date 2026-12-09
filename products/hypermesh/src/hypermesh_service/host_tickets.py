"""Which leases already have a gateway ticket. Not the ticket blob."""

from __future__ import annotations

import uuid
from collections.abc import Iterable

from hypermesh_service.domain.models import HostTicketPresence, IssuedTicket


def present_host_tickets(
    tickets: Iterable[IssuedTicket],
    revoked_lease_ids: Iterable[uuid.UUID],
) -> list[HostTicketPresence]:
    """One row per issued, non-revoked ticket with a non-empty blob.

    The blob and the client address stay on the gateway pull. Callers only
    learn that the host ticket exists.
    """

    revoked = set(revoked_lease_ids)
    rows: list[HostTicketPresence] = []
    for issued in tickets:
        if issued.lease_id in revoked:
            continue
        if not (issued.ticket or "").strip():
            continue
        rows.append(
            HostTicketPresence(
                lease_id=issued.lease_id,
                device_id=issued.device_id,
                ticket_present=True,
            )
        )
    rows.sort(key=lambda row: (str(row.device_id), str(row.lease_id)))
    return rows
