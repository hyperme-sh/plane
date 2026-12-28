"""Read-only TEST evidence of renewed heartbeats after a Plane rollout."""
from datetime import UTC, datetime
import logging
import os
import time

from hypermesh_service import startup_capacity as capacity
from hypermesh_service.fleet_health import DEFAULT_HEARTBEAT_STALE_S, ensure_fleet_health_config
from hypermesh_service.managed_lab_fixture import CLASSES, aliases


def sample():
    # snapshot closes the transaction and disposes the engine before any wait.
    store, states = capacity.snapshot(os.environ)
    if states["marketplace"] != "active":
        raise ValueError("Inactive TEST marketplace")
    devices = [d for d in store.devices_for(capacity.TENANT).values()
               if d.tenant_id == capacity.TENANT]
    now = datetime.now(UTC)
    window = ensure_fleet_health_config(store, capacity.TENANT).heartbeat_stale_s
    if not 1 <= window <= DEFAULT_HEARTBEAT_STALE_S:
        raise ValueError("Unsupported TEST freshness window")
    result = {}
    for alias, hardware in CLASSES.items():
        state = capacity.lab_state(devices, alias, hardware)
        if state != "lab":
            raise ValueError("Incomplete TEST lab")
        device = next(d for d in devices if d.archived_at is None and d.host_name == alias)
        seen = device.last_heartbeat_at
        result[alias] = (device.id, seen if seen.tzinfo else seen.replace(tzinfo=UTC),
                         capacity.heartbeat_status(store, devices, alias, state, now))
    return now, window, result


def observe():
    if set(aliases()) != set(CLASSES):
        raise ValueError("Expected all TEST lab slots")
    start, window, baseline = sample()
    if any(status == "future" for _, _, status in baseline.values()):
        raise ValueError("Invalid baseline")
    for index in (1, 2):
        time.sleep(window + 1)
        end, current_window, current = sample()
        if current_window != window or (end - start).total_seconds() < window:
            raise ValueError("Inconsistent TEST observation window")
        passed = True
        for alias, (device, seen, status) in current.items():
            if device != baseline[alias][0]:
                status = "replaced"
            elif status == "current" and seen <= start:
                status = "unchanged"
            passed &= status == "current"
            print(f"TEST heartbeat window {index} {alias} {status}", flush=True)
        if not passed:
            return False
        start = end
    return True


def main():
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        passed = observe()
    except Exception:
        raise SystemExit("TEST heartbeat observation unavailable") from None
    finally:
        logging.disable(previous)
    if not passed:
        raise SystemExit("TEST lab heartbeats did not advance")
    print("TEST heartbeat windows complete")


if __name__ == "__main__":
    main()
