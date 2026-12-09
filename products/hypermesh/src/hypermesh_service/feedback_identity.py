"""Current enrolled-machine identity for a future private feedback exchange."""

import asyncio
import os
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict

from hypermesh_service.bot_machine_routes import registration
from hypermesh_service.machine_identity import runtime_identity
from hypermesh_service.site_auth import bearer_secret
from hypermesh_service.tenant import require_tenant_id

router = APIRouter(prefix="/hypermesh/agent/feedback", tags=["feedback-identity"])
NO_STORE = {"Cache-Control": "no-store"}


class IdentityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1]
    device_id: UUID
    request_id: UUID


def refuse(status: int, message: str):
    raise HTTPException(status, message, headers=NO_STORE)


@router.post("/identity")
async def identity(body: IdentityRequest, request: Request, response: Response):
    response.headers.update(NO_STORE)
    if os.environ.get("FEEDBACK_IDENTITY_ENABLED") != "true":
        refuse(503, "Feedback identity unavailable")
    secret = bearer_secret(request) or ""
    if not secret.startswith("hm_msi_") or not body.device_id.int or not body.request_id.int:
        refuse(401, "Enrolled machine identity required")
    try:
        tenant = require_tenant_id(request)
        device = await runtime_identity(request, secret, body.device_id)
        if device != body.device_id:
            refuse(403, "Machine identity differs")
        bound = await registration(str(tenant), device)
    except HTTPException as exc:
        # Do not expose upstream authority details or authentication material.
        status = exc.status_code if exc.status_code in (400, 401, 403) else 503
        refuse(status, "Feedback identity unavailable")
    try:
        subject = UUID(bound["owner_sub"])
        if not subject.int:
            raise ValueError()
    except (ValueError, KeyError, TypeError, AttributeError):
        refuse(403, "Canonical registered owner required")
    return {
        "version": 1,
        "request_id": str(body.request_id),
        "tenant": str(tenant),
        "device": str(device),
        "subject": str(subject),
    }


def _read_grant_key(path: str) -> bytes:
    with open(path, "rb") as source:
        return source.read(4097)


@router.post("/grant")
async def grant(body: IdentityRequest, request: Request, response: Response):
    """A separate, short-lived credential; never forward the machine secret."""
    import base64
    import json
    import time
    from urllib.parse import urlsplit
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    response.headers.update(NO_STORE)
    if os.environ.get("FEEDBACK_GRANTS_ENABLED") != "true":
        refuse(503, "Feedback grants unavailable")
    issuer = os.environ.get("FEEDBACK_GRANT_ISSUER", "")
    try:
        url = urlsplit(issuer)
        if (not issuer.isascii() or len(issuer) > 200 or any(c.isspace() for c in issuer) or url.scheme != "https"
                or not url.hostname or url.username or url.password or url.query or url.fragment):
            raise ValueError()
        pem = await asyncio.to_thread(_read_grant_key, os.environ["FEEDBACK_GRANT_PRIVATE_KEY_FILE"])
        if len(pem) > 4096:
            raise ValueError()
        key = serialization.load_pem_private_key(pem, password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError()
    except (OSError, KeyError, ValueError, TypeError, UnsupportedAlgorithm):
        refuse(503, "Feedback grants unavailable")
    fact = await identity(body, request, response)
    now = int(time.time())
    claims = dict(iss=issuer, aud="hypermesh-feedback-v1", sub=fact["subject"],
                  tenant_id=fact["tenant"], device_id=fact["device"],
                  jti=fact["request_id"], iat=now, exp=now + 60,
                  token_use="native-feedback-v1")
    def encode(value):
        return base64.urlsafe_b64encode(value).rstrip(b"=")
    header = encode(b'{"alg":"EdDSA","typ":"JWT"}')
    payload = encode(json.dumps(claims, sort_keys=True, separators=(",", ":")).encode())
    signing_input = header + b"." + payload
    token = signing_input + b"." + encode(key.sign(signing_input))
    return {"version": 1, "grant": "hm_feedback_" + token.decode("ascii"), "expires_in": 60}
