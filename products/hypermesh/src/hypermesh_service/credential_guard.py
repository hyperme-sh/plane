"""Plane service bearer roles must be disjoint, whichever route is called."""
import os
import secrets
import re
from threading import Lock
from time import monotonic
from pathlib import Path

from fastapi import HTTPException, Request

MEDIA = "PLANE_STORAGE_MEDIA_TOKEN"
UPLOAD_BROKER = "HYPERMESH_MODEL_UPLOAD_BROKER_KEY"
PREFIXES = ("PLANE_", "HYPERMESH_")
UNAVAILABLE = "Service credential unavailable"


def check_strength(secret):
    # Generation must use 32 random bytes. Syntax and obvious placeholder
    # patterns can be checked at runtime, the source of randomness cannot.
    if (not re.fullmatch("[0-9a-f]{64}", secret) or len(set(secret)) < 8
            or secret in (secret + secret)[1:-1]):
        raise HTTPException(503, UNAVAILABLE)


_failure_lock = Lock()
AUTH_WINDOW = 10
AUTH_LIMIT = 8


def admit_media(request):
    """Bound rejected attempts per transport peer before file and database work."""
    secret = os.getenv(MEDIA, "")
    check_strength(secret)
    peer = request.client.host if request.client else "unknown"
    headers = request.headers.getlist("authorization")
    with _failure_lock:
        now = monotonic()
        failures = getattr(request.app.state, "media_auth_failures", None)
        if failures is None:
            failures = request.app.state.media_auth_failures = {}
        until, count = failures.get(peer, (now + AUTH_WINDOW, 0))
        if now >= until:
            failures.pop(peer)
            until, count = now + AUTH_WINDOW, 0
        if count >= AUTH_LIMIT:
            raise HTTPException(429, "Storage authentication throttled",
                                headers={"Retry-After": str(max(1, int(until - now + 1)))})
        if len(headers) == 1 and secrets.compare_digest(headers[0].encode(), ("Bearer " + secret).encode()):
            return
        if not count and len(failures) >= 1024:
            # Entries retain their first failure's insertion order.
            failures.pop(next(iter(failures)))
        failures[peer] = until, count + 1
    raise HTTPException(403, "Service credential required")


def credential_conflict(role, other):
    return HTTPException(503, f"Service credentials must differ for {role} and {other}")


def guard_credential(secret, role):
    if not secret:
        return  # Each existing transport owns its missing-credential response.
    if role == MEDIA:
        check_strength(secret)
        from hypermesh_service.key_registry_auth import read_key_registry_token
        path = os.getenv("API_KEYS_FINGERPRINT_TOKEN_FILE")
        if path and read_key_registry_token(path) == secret:
            raise credential_conflict(role, "API_KEYS_FINGERPRINT_TOKEN_FILE")
    for name, value in os.environ.items():
        if role.startswith("HYPERMESH_") and name != MEDIA:
            continue
        if not name.startswith(PREFIXES) or name == role or not value:
            continue
        if (name == UPLOAD_BROKER or name.endswith(("_TOKEN", "_SERVICE_SECRET", "_API_KEY"))) and (
                value.strip() == secret.strip()):
            raise credential_conflict(role, name)
        if name.endswith("_TOKEN_FILE") and name != role + "_FILE" and (
                role == MEDIA or name == "PLANE_PAYMENT_READ_TOKEN_FILE"):
            try:
                if Path(value).read_text().strip() == secret.strip():
                    raise credential_conflict(role, name)
            except (OSError, UnicodeError):
                raise HTTPException(503, UNAVAILABLE) from None


def check_media_configuration(settings):
    # Fail startup before any other router (including generic internal routes)
    # can accept the same credential through a different authentication header.
    secret = os.getenv(MEDIA, "")
    if not secret:
        return
    guard_credential(secret, MEDIA)
    for name in ("hypermesh_internal_token", "host_binding_internal_token", "payment_internal_token"):
        if secret == (getattr(settings, name, None) or "").strip():
            raise credential_conflict(MEDIA, name.upper())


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
