"""Request one ordinary TEST delegation sweep from inside the Plane container."""
import asyncio
import os

from hypermesh_service import startup_delegation
from hypermesh_service.persist import SqlPersistSession
from hypermesh_service.store import HypermeshStore


async def request():
    # enabled() checks the TEST issuer, Compose database and fixture ownership.
    if not startup_delegation.enabled():
        raise RuntimeError("TEST delegation unavailable")
    persist = SqlPersistSession.from_url(os.environ["DATABASE_URL"])
    try:
        store = HypermeshStore(persist)
        if store.shared_capacity is None:
            raise RuntimeError("Shared capacity unavailable")
        try:
            store.shared_capacity.refresh_devices()
            # The normal owner sweep reserves physical capacity, allocates peers
            # and checks acknowledgements. This process only queues contracts.
            return await startup_delegation.reconcile(store, on_demand=True)
        finally:
            store.shared_capacity.engine.dispose()
    finally:
        persist.dispose()


if __name__ == "__main__":
    try:
        accepted = asyncio.run(request())
    except Exception:
        raise SystemExit("TEST delegation request unavailable") from None
    if not accepted:
        raise SystemExit("TEST delegation sweep busy")
    print("TEST delegation sweep complete")
