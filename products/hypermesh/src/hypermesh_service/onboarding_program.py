"""Strict onboarding probe of the configured AIuditor program service.

Unlike legacy certification selection, this never substitutes local suites.
Only redacted fixed states leave this module; credentials and responses stay local.
"""
from __future__ import annotations

import asyncio
import json
import math
import re
import uuid
from datetime import datetime
from typing import Literal

import httpx

from hypermesh_service.aiuditor_writer import required_writer, writer_for_role

ProgramState = Literal[
    "ready", "unconfigured", "unavailable", "unauthorized",
    "writer_mismatch", "missing_suite", "invalid_response",
]
BODY_LIMIT = 64 * 1024
MAX_TIMEOUT_S = 10.0


class _ProbeFailure(Exception):
    def __init__(self, state: ProgramState):
        self.state = state


async def _read_json(client: httpx.AsyncClient, url: str, *, headers: dict,
                     params: dict) -> object:
    async with client.stream("GET", url, headers=headers, params=params) as response:
        if response.status_code in (401, 403):
            raise _ProbeFailure("unauthorized")
        if response.status_code >= 500:
            raise _ProbeFailure("unavailable")
        if response.status_code != 200:
            raise _ProbeFailure("invalid_response")
        raw = bytearray()
        async for chunk in response.aiter_bytes(chunk_size=4096):
            if len(raw) + len(chunk) > BODY_LIMIT:
                raise _ProbeFailure("invalid_response")
            raw.extend(chunk)
        try:
            return json.loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            raise _ProbeFailure("invalid_response") from None


def _identifier(value: object) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 120
            and value == value.strip() and all(32 <= ord(c) < 127 for c in value))


def _validate_suite(body: object, tenant_id: uuid.UUID, class_id: str) -> ProgramState:
    if not isinstance(body, list) or len(body) > 128:
        return "invalid_response"
    if not body:
        return "missing_suite"
    seen: set[str] = set()
    for row in body:
        if not isinstance(row, dict):
            return "invalid_response"
        try:
            if uuid.UUID(row["tenant_id"]) != tenant_id:
                return "invalid_response"
            uuid.UUID(row["id"])
        except (KeyError, ValueError, TypeError, AttributeError):
            return "invalid_response"
        if (row.get("class_id") != class_id
                or not _identifier(row.get("catalog_id"))
                or not _identifier(row.get("pack_id"))
                or row["catalog_id"] in seen):
            return "invalid_response"
        seen.add(row["catalog_id"])
    return "ready"


async def probe_program(*, base_url: str, internal_token: str,
                        tenant_id: uuid.UUID, class_id: str, nonce: str,
                        timeout_s: float = MAX_TIMEOUT_S,
                        transport: httpx.AsyncBaseTransport | None = None) -> ProgramState:
    """Validate writer metadata and authenticated tenant/class suite membership.

    The configured origin is the service trust boundary. Internal compose URLs
    may use HTTP; this does not prove a host-to-AIuditor tunnel or run a benchmark.
    A single deadline covers both requests, response bodies, and transport close.
    """
    try:
        url = httpx.URL(base_url)
        if (url.scheme not in ("http", "https") or not url.host or url.username
                or url.password or url.query or url.fragment or not internal_token.strip()
                or not math.isfinite(timeout_s) or timeout_s <= 0):
            return "unconfigured"
    except (TypeError, ValueError, httpx.InvalidURL):
        return "unconfigured"
    if not _identifier(class_id) or re.fullmatch(r"[a-f0-9]{64}", nonce) is None:
        return "invalid_response"
    headers = {
        "X-Internal-Token": internal_token, "X-Tenant-ID": str(tenant_id),
        "Cache-Control": "no-store", "Pragma": "no-cache",
    }
    # Bust intermediary caches without introducing a new upstream API contract.
    params = {"_onboarding_nonce": nonce}
    base = str(url).rstrip("/")
    try:
        async with asyncio.timeout(min(timeout_s, MAX_TIMEOUT_S)):
            async with httpx.AsyncClient(timeout=min(timeout_s, MAX_TIMEOUT_S),
                                         follow_redirects=False, trust_env=False,
                                         transport=transport) as client:
                meta = await _read_json(client, base + "/api/v1/aiuditor/meta",
                                        headers=headers, params=params)
                if not isinstance(meta, dict):
                    return "invalid_response"
                role, writer = meta.get("role"), meta.get("writer")
                if (role not in ("global", "operator", "witness")
                        or writer != writer_for_role(role)):
                    return "invalid_response"
                expected = required_writer()
                if writer == "none" or (expected not in ("", "any") and writer != expected):
                    return "writer_mismatch"
                suite = await _read_json(client, base + "/api/v1/aiuditor/suite",
                                         headers=headers, params={**params, "class_id": class_id})
                return _validate_suite(suite, tenant_id, class_id)
    except _ProbeFailure as exc:
        return exc.state
    except (httpx.HTTPError, TimeoutError, ValueError):
        return "unavailable"


def _valid_envelope_row(row: object, tenant_id: uuid.UUID, class_id: str) -> bool:
    if not isinstance(row, dict):
        return False
    try:
        uuid.UUID(row["id"])
        if uuid.UUID(row["tenant_id"]) != tenant_id or row["class_id"] != class_id:
            return False
        for key in ("created_at", "updated_at"):
            if datetime.fromisoformat(row[key].replace("Z", "+00:00")).tzinfo is None:
                return False
        if (not _identifier(row["catalog_id"]) or len(row["catalog_id"]) > 64
                or not _identifier(row["runtime"]) or len(row["runtime"]) > 64
                or re.fullmatch(r"sha256:[a-f0-9]{64}", row["file_hash"]) is None
                or type(row["fit"]) is not bool):
            return False
        quant, context = row.get("quant"), row.get("context")
        if quant is not None and (not isinstance(quant, str) or len(quant) > 32):
            return False
        if context is not None and (type(context) is not int or not 0 <= context <= 1000000):
            return False
        for key in ("decode_tok_s", "thermal_c"):
            value = row.get(key)
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value)
                                      or (key == "decode_tok_s" and value < 0)):
                return False
        return True
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


async def certification_program(program, *, tenant_id: uuid.UUID, class_id: str, nonce: str, allow_missing: bool = False, expected_runtime: str = "nvidia") -> dict:
    """Freeze one supported core suite and its authoritative class envelope.

    No fallback, no host-selected catalog, no permissive legacy envelope client.
    Multi-member programs require a future multi-workload protocol.
    """
    from hypermesh_service.program_client import HttpProgramClient
    from fastapi import HTTPException

    if not isinstance(program, HttpProgramClient):
        raise HTTPException(409, "Configure an authenticated AIuditor certification program")
    if await program.onboarding_state(tenant_id=tenant_id, class_id=class_id, nonce=nonce) != "ready":
        raise HTTPException(409, "AIuditor certification program is not ready")
    try:
        async with asyncio.timeout(MAX_TIMEOUT_S):
            async with httpx.AsyncClient(timeout=MAX_TIMEOUT_S, follow_redirects=False,
                                         trust_env=False, transport=program._transport) as client:
                headers = program._headers(tenant_id)
                params = {"class_id": class_id, "_onboarding_nonce": nonce}
                suite = await _read_json(client, program._base + "/api/v1/aiuditor/suite",
                                         headers=headers, params=params)
                if (_validate_suite(suite, tenant_id, class_id) != "ready"
                        or len(suite) != 1 or suite[0]["pack_id"] not in ("pack-v1", "thin-v1")):
                    raise ValueError()
                catalog = suite[0]["catalog_id"]
                rows = await _read_json(client, program._base + "/api/v1/aiuditor/envelopes",
                                        headers=headers, params=params)
                if not isinstance(rows, list) or len(rows) > 128:
                    raise ValueError()
                matches = [r for r in rows if isinstance(r, dict)
                           and r.get("catalog_id") == catalog and r.get("class_id") == class_id
                           and r.get("tenant_id") == str(tenant_id)
                           and r.get("measurement_verified") is True]
                target_rows = [r for r in rows if isinstance(r, dict)
                               and r.get("catalog_id") == catalog and r.get("class_id") == class_id
                               and r.get("tenant_id") == str(tenant_id)]
                if not matches and target_rows and not allow_missing:
                    raise HTTPException(409, "Existing unverified baseline cannot issue a certificate; collect fresh qualification measurements")
                if not matches and allow_missing:
                    # Candidate collection does not require a trusted reference.
                    # Invalid, unauthorized or failed reads are still not a reference.
                    if any(not _valid_envelope_row(r, tenant_id, class_id) for r in rows):
                        raise ValueError()
                    result = {"missing_baseline": True, "suite_id": suite[0]["pack_id"],
                              "catalog_id": catalog}
                    if target_rows:
                        result["unverified_baseline"] = True
                    return result
                if len(matches) != 1:
                    raise ValueError()
                row = matches[0]
                decode = row.get("decode_tok_s")
                context = row.get("context")
                thermal = row.get("thermal_c")
                if (row.get("fit") is not True or row.get("runtime") != expected_runtime
                        or not isinstance(decode, (int, float)) or isinstance(decode, bool)
                        or not math.isfinite(decode) or decode <= 0
                        or not isinstance(context, int) or isinstance(context, bool)
                        or not 512 <= context <= 131072
                        or re.fullmatch(r"sha256:[0-9a-f]{64}", str(row.get("file_hash"))) is None
                        or (thermal is not None and (not isinstance(thermal, (int, float))
                            or isinstance(thermal, bool) or not math.isfinite(thermal)))):
                    raise ValueError()
                result = {"suite_id": suite[0]["pack_id"], "catalog_id": catalog,
                        "file_hash": row["file_hash"], "context_tokens": context,
                        "decode_tok_s": float(decode), "thermal_c": thermal}
                if allow_missing:
                    result["baseline_source"] = {key: row.get(key) for key in
                        ("lab_origin", "lab_job_id", "lab_device_id", "binding_sha256")}
                return result
    except (_ProbeFailure, httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError):
        raise HTTPException(409, "A complete supported AIuditor class envelope is required") from None
