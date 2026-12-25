"""Plane service bearer roles must be disjoint, whichever route is called."""
import os
from pathlib import Path

from fastapi import HTTPException

MEDIA = "PLANE_STORAGE_MEDIA_TOKEN"
PAYMENT_READ = "PLANE_PAYMENT_READ_TOKEN"
UNAVAILABLE = "Service credential unavailable"


def guard_credential(secret, role):
    if not secret:
        return  # Each existing transport owns its missing-credential response.
    for name, value in os.environ.items():
        if name != role and name.startswith("PLANE_") and name.endswith("_TOKEN") and value.strip() == secret:
            raise HTTPException(503, UNAVAILABLE)
    path = os.getenv(PAYMENT_READ + "_FILE")
    if path and role != PAYMENT_READ:
        try:
            if Path(path).read_text().strip() == secret:
                raise HTTPException(503, UNAVAILABLE)
        except (OSError, UnicodeError):
            raise HTTPException(503, UNAVAILABLE) from None
