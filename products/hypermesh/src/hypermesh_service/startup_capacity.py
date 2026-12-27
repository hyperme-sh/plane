"""Read-only TEST inventory for the startup consumers' two catalog targets."""
from contextlib import nullcontext
from datetime import UTC, datetime
import json
import logging
import os
import sys

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from hypermesh_service.catalog_pack import CATALOG_LLAMA_8B, CATALOG_LLAMA_8B_NX
from hypermesh_service.certified_pairs import certified_catalog_ids_by_device
from hypermesh_service.domain.models import SellState
from hypermesh_service.fleet_health import attach_host_health
from hypermesh_service.leases import list_renter_host_devices
from hypermesh_service.persist import MemoryPersistSession, SqlPersistSession
from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID as TENANT
from hypermesh_service.startup_lease import database
from hypermesh_service.store import HypermeshStore

HOSTS = ("AGX64-1", "J4012-1", "MACMINI-1")
CATALOGS = (CATALOG_LLAMA_8B, CATALOG_LLAMA_8B_NX)
TABLES = ("devices", "device_health", "fleet_health_config", "classes", "catalog",
          "scorecards", "jobs", "leases", "tunnels")


class Inventory(MemoryPersistSession):
    """Detach placement from SQL while retaining native lab and benchmark holds."""

    def __init__(self, rows, reserved):
        super().__init__({name: {str(TENANT): rows[name]} for name in TABLES})
        self.reserved = reserved

    def reserved_lab_devices(self, tenant_id):
        if tenant_id != TENANT:
            raise ValueError("Unexpected tenant")
        return self.reserved


def snapshot(env):
    engine = create_engine(database(env), hide_parameters=True, connect_args={
        "options": "-c default_transaction_read_only=on -c statement_timeout=10000",
        "connect_timeout": 5,
    })
    try:
        with Session(engine) as session:
            # Both reads must see the same repeatable-read transaction. The
            # outer Session owns rollback and closes before any evaluation.
            source = SqlPersistSession(lambda: nullcontext(session))
            rows = source.load_rows_snapshot(TABLES, TENANT)
            reserved = source.reserved_lab_devices(TENANT)
    finally:
        engine.dispose()
    return HypermeshStore(Inventory(rows, reserved))


def host_state(store, device, now):
    if not device.enrolled:
        return "not_enrolled"
    if device.last_heartbeat_at is None:
        return "heartbeat_missing"
    tunnel = store.tunnel_for_device(TENANT, device.id)
    status = attach_host_health(store, device, device.to_host_status(tunnel), now=now)
    if status.stale or device.last_heartbeat_at > now:
        return "stale"
    if not status.host_build or status.host_build.channel != "test":
        return "wrong_channel"
    if status.sell_state == SellState.PAUSED:
        return "paused"
    if status.certification_fresh is not True:
        return "uncertified"
    if store.active_lease_on_device(TENANT, device.id) or device.id in store.reserved_lab_devices(TENANT):
        return "occupied"
    if (status.tunnel_readiness != "ready" or not tunnel or not tunnel.assigned_gateway_id
            or tunnel.revoked_at or (tunnel.expires_at and tunnel.expires_at <= now)):
        return "tunnel_pending"
    return "candidate"


def assessment(store, matches, catalog, eligible, certified, now):
    if not matches:
        return "missing"
    if len(matches) != 1:
        return "ambiguous"
    device = matches[0]
    state = host_state(store, device, now)
    if state not in ("candidate", "tunnel_pending"):
        return state
    entry = store.catalog_for(TENANT).get(catalog)
    if entry is None:
        return "missing"
    if device.class_id != entry.class_id:
        return "class_mismatch"
    if catalog not in certified.get(device.id, ()):
        return "uncertified"
    if device.id not in eligible:
        return "ineligible"
    return state


def report(store):
    now = datetime.now(UTC)
    eligible = {catalog: {device.id for device in list_renter_host_devices(store, TENANT, catalog)}
                for catalog in CATALOGS}
    certified = certified_catalog_ids_by_device(store, TENANT)
    lines = []
    for host in HOSTS:
        matches = [device for device in store.devices_for(TENANT).values()
                   if device.archived_at is None and device.tenant_id == TENANT
                   and (device.host_name or "").lower() == host.lower()]
        for catalog in CATALOGS:
            reason = assessment(store, matches, catalog, eligible[catalog], certified, now)
            lines.append(f"TEST capacity {host} {catalog} {reason}")
    return "\n".join(lines)


def unique(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate fields")
    return values


def main():
    # Native placement diagnostics contain device IDs. Only the six bounded
    # classifications may leave this single-process command.
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        raw = sys.stdin.buffer.read(1025)
        if len(raw) > 1024 or json.loads(raw.decode("ascii"), object_pairs_hook=unique) != {
                "hosts": list(HOSTS), "catalogs": list(CATALOGS)}:
            raise ValueError("Unexpected inventory")
        result = report(snapshot(os.environ))
    except Exception:
        raise SystemExit("TEST capacity unavailable") from None
    finally:
        logging.disable(previous)
    print(result)


if __name__ == "__main__":
    main()
