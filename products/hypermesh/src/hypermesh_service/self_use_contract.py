"""Explicit non-financial authority; never selected for a paid checkout."""
from datetime import datetime, timedelta
import os
from pathlib import Path

from fastapi import HTTPException
from hypermesh_service.contract_client import HttpContractClient

PROTOCOL = "hypermesh-self-use-contract/1"


class SelfUseContractClient(HttpContractClient):
    meta_path = "/v1/meta"
    fulfill_path = "/v1/contracts/fulfill"
    rail = "self-use"

    def validate_meta(self, body):
        if (body.get("protocol") != PROTOCOL or body.get("writer") != "self-use"
                or body.get("financial") is not False):
            raise HTTPException(503, "Self-use authority protocol mismatch")

    def validate_payload(self, payload):
        if payload["reserved_hours"] != 1 or set(payload["meters"]) != {"wall_time", "capacity_block"}:
            raise HTTPException(422, "Self-use authority requires a one-hour capacity contract")

    def validate_record(self, body):
        if (body.get("protocol") != PROTOCOL or body.get("signed_by") != "organization-self-use-authority"
                or datetime.fromisoformat(body["until"]) - datetime.fromisoformat(body["signed_at"]) != timedelta(hours=1)):
            raise ValueError("Invalid self-use authority record")

    def minimum_remaining(self, reserved_hours):
        # Durable retries retain original expiry, never a fresh hour.
        return timedelta(0)


def configured_authority():
    base = os.environ.get("SELF_USE_CONTRACT_AUTHORITY_URL", "").strip()
    token_file = os.environ.get("SELF_USE_CONTRACT_AUTHORITY_TOKEN_FILE", "").strip()
    if not base and not token_file:
        return None
    if not base or not token_file:
        raise HTTPException(503, "Self-use authority configuration incomplete")
    try:
        token = Path(token_file).read_text().strip()
    except OSError:
        raise HTTPException(503, "Self-use authority credential unavailable") from None
    if len(token) < 32:
        raise HTTPException(503, "Self-use authority credential invalid")
    return SelfUseContractClient(base, internal_token=token)
