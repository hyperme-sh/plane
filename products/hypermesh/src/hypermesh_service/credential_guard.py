"""Plane service bearer roles must be disjoint, whichever route is called."""
import os
import secrets
from pathlib import Path

from fastapi import HTTPException, Request

MEDIA = "PLANE_STORAGE_MEDIA_TOKEN"
PREFIXES = ("PLANE_", "HYPERMESH_")
UNAVAILABLE = "Service credential unavailable"


def guard_credential(secret, role):
    if not secret:
        return  # Each existing transport owns its missing-credential response.
    if role == MEDIA:
        from hypermesh_service.key_registry_auth import read_key_registry_token
        path = os.getenv("API_KEYS_FINGERPRINT_TOKEN_FILE")
        if path and read_key_registry_token(path) == secret:
            raise HTTPException(503, UNAVAILABLE)
    for name, value in os.environ.items():
        if role.startswith("HYPERMESH_") and name != MEDIA:
            continue
        if not name.startswith(PREFIXES) or name == role or not value:
            continue
        if name.endswith(("_TOKEN", "_SERVICE_SECRET", "_API_KEY")) and value.strip() == secret.strip():
            raise HTTPException(503, UNAVAILABLE)
        if name.endswith("_TOKEN_FILE") and name != role + "_FILE" and (
                role == MEDIA or name == "PLANE_PAYMENT_READ_TOKEN_FILE"):
            try:
                if Path(value).read_text().strip() == secret.strip():
                    raise HTTPException(503, UNAVAILABLE)
            except (OSError, UnicodeError):
                raise HTTPException(503, UNAVAILABLE) from None


def check_media_configuration(settings):
    # Fail startup before any other router (including generic internal routes)
    # can accept the same credential through a different authentication header.
    secret = os.getenv(MEDIA, "").strip()
    if not secret:
        return
    guard_credential(secret, MEDIA)
    for name in ("hypermesh_internal_token", "host_binding_internal_token", "payment_internal_token"):
        if secret == (getattr(settings, name, None) or "").strip():
            raise HTTPException(503, UNAVAILABLE)


async def isolate_media_token(request: Request):
    """Reject reuse on any other Plane route, including credentials rotated at runtime."""
    token = os.getenv(MEDIA, "").strip()
    if not token or getattr(request.scope.get("endpoint"), "__module__", "") == "hypermesh_service.storage_recovery":
        return
    encoded = token.encode()
    for name, value in request.scope.get("headers", []):
        if name.lower() == b"authorization":
            value = value.strip().rsplit(None, 1)[-1] if value.strip() else b""
        if secrets.compare_digest(value.strip(), encoded):
            raise HTTPException(403, "Service credential refused")
