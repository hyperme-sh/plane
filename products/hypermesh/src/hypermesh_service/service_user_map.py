"""Recorded service→user map for purpose=service lease create (P0-D B).

In-process registry for tests and local operator binds. Production also
reads ``api_keys.created_by_sub`` when a DB is present (payment provider
person_repo). Hypermesh unit tests have no users table.
"""

from __future__ import annotations

import uuid

_BINDINGS: dict[str, uuid.UUID] = {}


def _key(sub: str) -> str:
    raw = str(sub or "").strip()
    if raw.startswith("apikey:"):
        return raw.split(":", 1)[1]
    return raw


def bind_service_user(key_record_id: uuid.UUID | str, user_id: uuid.UUID) -> None:
    _BINDINGS[str(key_record_id)] = user_id


def clear_service_user_map() -> None:
    _BINDINGS.clear()


def resolve_service_user(sub: str | None) -> uuid.UUID | None:
    raw = str(sub or "").strip()
    if not raw:
        return None
    key = _key(raw)
    found = _BINDINGS.get(key)
    if found is not None:
        return found
    return _BINDINGS.get(raw)
