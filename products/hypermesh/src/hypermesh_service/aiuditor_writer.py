"""Refuse a non-market AIuditor when this Hypermesh is the public market.

Checkout calls GET /api/v1/aiuditor/meta before fulfill. Allocate and
auditor-ticket hops send X-Aiuditor-Role. A private plane sets
AIUDITOR_REQUIRED_WRITER=private (or any).
"""

from __future__ import annotations

import os

from fastapi import HTTPException, Request

ROLE_HEADER = "X-Aiuditor-Role"
WRITER_MISMATCH = "AIuditor writer is not the market SoT"

_ROLE_WRITER = {
    "global": "market",
    "operator": "private",
    "witness": "none",
}


def required_writer() -> str:
    return (os.environ.get("AIUDITOR_REQUIRED_WRITER") or "market").strip().lower()


def writer_for_role(role: str | None) -> str | None:
    if not role:
        return None
    return _ROLE_WRITER.get(role.strip().lower())


def require_writer(writer: str | None) -> None:
    needed = required_writer()
    if not needed or needed == "any":
        return
    if (writer or "").strip().lower() != needed:
        raise HTTPException(status_code=503, detail=WRITER_MISMATCH)


def require_inbound_writer(request: Request) -> None:
    raw = request.headers.get(ROLE_HEADER)
    if not raw:
        return
    needed = required_writer()
    if not needed or needed == "any":
        return
    if writer_for_role(raw) != needed:
        raise HTTPException(status_code=403, detail=WRITER_MISMATCH)
