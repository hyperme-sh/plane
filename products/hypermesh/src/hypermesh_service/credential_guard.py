"""Plane service bearer roles must be disjoint, whichever route is called."""
import os
from pathlib import Path

from fastapi import HTTPException

MEDIA = "PLANE_STORAGE_MEDIA_TOKEN"
PREFIXES = ("PLANE_", "HYPERMESH_")
UNAVAILABLE = "Service credential unavailable"


def guard_credential(secret, role):
    if not secret:
        return  # Each existing transport owns its missing-credential response.
    for name, value in os.environ.items():
        if role.startswith("HYPERMESH_") and name != MEDIA:
            continue
        if not name.startswith(PREFIXES) or name == role or not value:
            continue
        if name.endswith("_TOKEN") and value.strip() == secret.strip():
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
