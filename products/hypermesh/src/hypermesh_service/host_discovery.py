"""Name lookup is discovery only; device credentials authenticate the host."""
import os


class HostDiscoveryError(ValueError):
    pass


def smoke_host_name() -> str:
    name = os.environ.get("HYPERMESH_SMOKE_HOST_NAME", "").strip()
    if not name:
        raise HostDiscoveryError("HYPERMESH_SMOKE_HOST_NAME is required")
    return name


def enrolled_host(rows, name: str):
    matches = [
        row for row in rows
        if isinstance(row, dict) and row.get("host_name") == name and row.get("enrolled")
        and not row.get("archived_at") and row.get("role", "host") == "host"
    ]
    if not matches:
        raise HostDiscoveryError(f"no host named {name} enrolled")
    if len(matches) != 1:
        raise HostDiscoveryError(f"multiple hosts named {name} enrolled")
    return matches[0]
