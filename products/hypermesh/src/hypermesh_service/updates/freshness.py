"""Compare reported Host builds with their moving release channels."""
import asyncio
import os
from datetime import UTC, datetime, timedelta

from hypermesh_service.updates.source import UpdateSourceUnavailable

def configured_grace():
    seconds = int(os.environ.get("HYPERMESH_HOST_UPDATE_GRACE_S", "86400"))
    if not 60 <= seconds <= 30 * 86400:
        raise ValueError("HYPERMESH_HOST_UPDATE_GRACE_S must be between 60 and 2592000")
    return timedelta(seconds=seconds)


async def refresh_channel_builds(store, source):
    for channel in ("test", "prod"):
        try:
            latest = await asyncio.wait_for(source.channel_build(channel), timeout=4)
        except (UpdateSourceUnavailable, TimeoutError):
            continue  # An outage must not erase an already observed update.
        if latest is not None and latest[1] is not None and latest[1].tzinfo is not None:
            previous = store.host_channel_builds.get(channel)
            if previous is None or latest[0] > previous[0]:
                store.host_channel_builds[channel] = latest


def host_update_status(store, health, *, now=None):
    if health is None or not health.build_number:
        return None
    channel_build = store.host_channel_builds.get(health.build_channel)
    if channel_build is None:
        return None
    latest, published_at = channel_build
    deadline = published_at + store.host_update_grace
    overdue = health.build_number < latest and (now or datetime.now(UTC)) >= deadline
    return {
        "channel": health.build_channel,
        "installed_build": health.build_number,
        "latest_build": latest,
        "update_due_at": deadline if health.build_number < latest else None,
        "update_overdue": overdue,
    }


def host_update_overdue(store, device):
    health = store.device_health_for(device.tenant_id).get(device.id)
    status = host_update_status(store, health)
    return status is not None and status["update_overdue"]
