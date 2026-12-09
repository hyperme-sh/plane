"""Read-only pan-test deployment checks, run inside hypermesh-service.

No enrollment, lease creation, certification, or remint-block changes. Credentials are
read from the container environment and sent only to the internal device read.
"""
from __future__ import annotations

import os
import sys

import httpx

from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID
from hypermesh_service.host_discovery import HostDiscoveryError, enrolled_host, smoke_host_name

EDGE = "http://controlplane-edge:8000/api/v1/hypermesh"
SERVICE = "http://hypermesh-service:8000/api/v1/hypermesh"


class SmokeFailure(Exception):
    """A sanitized deployment failure, safe to print in refresh logs."""


def check(client: httpx.Client, token: str) -> None:
    try:
        name = smoke_host_name()
    except HostDiscoveryError as exc:
        raise SmokeFailure(str(exc)) from None
    if not token.strip():
        raise SmokeFailure("HYPERMESH_INTERNAL_TOKEN is missing")
    for path in ("ready", "catalog", "classes"):
        try:
            response = client.get(f"{EDGE}/{path}", follow_redirects=False)
        except httpx.HTTPError:
            raise SmokeFailure(f"{path}: request failed") from None
        if response.status_code != 200:
            raise SmokeFailure(f"{path}: HTTP {response.status_code}")
    try:
        response = client.get(
            f"{SERVICE}/devices",
            headers={"X-Internal-Token": token, "X-Tenant-ID": str(MARKETPLACE_TENANT_ID)},
            follow_redirects=False,
        )
    except httpx.HTTPError:
        raise SmokeFailure("devices: request failed") from None
    if response.status_code != 200:
        raise SmokeFailure(f"devices: HTTP {response.status_code}")
    try:
        rows = response.json()
    except ValueError:
        raise SmokeFailure("devices: invalid JSON") from None
    if not isinstance(rows, list):
        raise SmokeFailure("devices: expected a list")
    try:
        enrolled_host([row for row in rows if isinstance(row, dict)], name)
    except HostDiscoveryError as exc:
        raise SmokeFailure(str(exc)) from None


def main() -> int:
    try:
        # Avoid proxy environment variables forwarding internal credentials.
        with httpx.Client(timeout=5.0, trust_env=False) as client:
            check(client, os.environ.get("HYPERMESH_INTERNAL_TOKEN", ""))
    except SmokeFailure as exc:
        print(f"Hypermesh smoke failed: {exc}", file=sys.stderr)
        return 1
    print("Hypermesh smoke passed: ready, catalog, classes, configured enrolled host")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
