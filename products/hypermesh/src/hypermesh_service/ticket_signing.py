"""Plane-only signing material delivered through a mounted secret file."""
import base64
import os
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from hypermesh_ticket import TicketError, issue_ticket

KEY_FILE = "HYPERMESH_TICKET_ED25519_PRIVATE_KEY_FILE"


def signing_key():
    if any(os.environ.get(name, "").strip() for name in (
        "HYPERMESH_TICKET_ED25519_PRIVATE_KEY", "HYPERMESH_DEV",
    )):
        raise TicketError("Inline ticket signing configuration is forbidden")
    path = os.environ.get(KEY_FILE, "").strip()
    if not path or not Path(path).is_absolute():
        raise TicketError(f"{KEY_FILE} must name an absolute secret file")
    try:
        # Bound reads and suppress parser/path details from secret-bearing errors.
        with open(path, "rb") as source:
            raw = source.read(257)
        seed = base64.b64decode(raw.strip(), validate=True)
        if len(raw) > 256 or len(seed) != 32:
            raise ValueError()
        return Ed25519PrivateKey.from_private_bytes(seed)
    except (OSError, ValueError):
        raise TicketError("Ticket signing secret file is unavailable or invalid") from None


def sign_ticket(claims):
    return issue_ticket(claims, private_key=signing_key())
