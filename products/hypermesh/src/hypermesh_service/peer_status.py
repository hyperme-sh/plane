"""Four-field peer status; User owns the active-ban fingerprint."""
import asyncio
import os
import re
from datetime import UTC, datetime
from urllib.parse import urlsplit
from pathlib import Path
import httpx
from sqlalchemy import text
from hypermesh_service.peer_handshake import remaining

FIELDS = frozenset({"alive", "load_band", "ban_hash", "computed_at"})
BANDS = frozenset({"idle", "low", "busy", "full", "unknown"})


def band(active, capacity):
    if type(active) is not int or type(capacity) is not int or active < 0 or capacity < 0:
        return "unknown"
    if active == 0:
        return "idle"
    if capacity == 0 or active >= capacity:
        return "full"
    return "low" if active * 2 < capacity else "busy"


async def _bounded_request(url, *, client_factory=httpx.AsyncClient, deadline=5, **kwargs):
    # One wall-clock deadline includes connect, headers and all response bytes.
    async with asyncio.timeout(deadline):
        async with client_factory() as client:
            headers = dict(kwargs.pop("headers", {}), **{"Accept-Encoding": "identity"})
            async with client.stream("POST", url, headers=headers, **kwargs) as response:
                response.raise_for_status()
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise ValueError("Compressed ban fingerprint refused")
                raw = bytearray()
                async for chunk in response.aiter_raw(chunk_size=1024):
                    raw.extend(chunk)
                    if len(raw) > 1024:
                        raise ValueError("Oversized ban fingerprint")
                return httpx.Response(response.status_code, content=bytes(raw), request=response.request)


def bounded_request(url, **kwargs):
    # The peer listener is synchronous and calls this from its bounded worker.
    return asyncio.run(_bounded_request(url, **kwargs))


class Source:
    def __init__(self, url, token, *, request=bounded_request):
        self.url, self.token, self.request = url, token, request

    def __call__(self, tenant, session):
        reply = self.request(self.url, json={"tenant_id":tenant},
            headers={"Authorization":"Bearer "+self.token}, timeout=remaining(), deadline=remaining(), follow_redirects=False)
        reply.raise_for_status()
        if len(reply.content) > 1024:
            raise ValueError("Oversized ban fingerprint")
        value = reply.json()
        if set(value) != {"ban_hash","computed_at"} or not re.fullmatch(r"sha256-v1:[0-9a-f]{64}",value["ban_hash"]):
            raise ValueError("Invalid ban fingerprint")
        when = datetime.fromisoformat(value["computed_at"].replace("Z","+00:00"))
        if when.tzinfo is None or not 0 <= (datetime.now(UTC)-when).total_seconds() <= 15:
            raise ValueError("Stale ban fingerprint")
        remaining()
        # Coarse tenant-local scheduling load, never exported counts.
        active = session.scalar(text("SELECT count(*) FROM hypermesh_leases WHERE tenant_id=:tenant AND status='active'"), {"tenant":tenant})
        capacity = session.scalar(text("SELECT count(*) FROM hypermesh_devices WHERE tenant_id=:tenant AND enrolled=true"), {"tenant":tenant})
        result = dict(alive=True,load_band=band(active,capacity),ban_hash=value["ban_hash"],computed_at=when.isoformat())
        assert set(result) == FIELDS
        return result


def configured_source():
    url = os.environ.get("HYPERMESH_PEER_BAN_DIGEST_URL")
    token_file = os.environ.get("HYPERMESH_PEER_BAN_TOKEN_FILE")
    if not url and not token_file:
        return None
    parsed = urlsplit(url or "")
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Expected private User HTTPS endpoint")
    if not token_file:
        raise ValueError("Peer ban reader credential required")
    token = Path(token_file).read_text().strip()
    if not token:
        raise ValueError("Empty peer ban credential")
    return Source(url,token)
