"""Enrollment attestation and relay to the AIuditor credential authority.

Hypermesh never mints network credentials. Its registration row only remembers
that the legacy bootstrap credential has been exchanged for machine authority.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from contextvars import ContextVar
import os
import re
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from typing import Literal
from urllib.parse import urlsplit

import httpx
from hypermesh_service.identity_authority import subject_banned, tenant_is_active
from controlplane_tenancy.db_session import get_db_session
from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.host_onboarding import OnboardingCheck, authenticated_snapshot
from hypermesh_service.models import HypermeshDevice, HypermeshHostRegistration
from hypermesh_service.onboarding_certification import transaction
from hypermesh_service.site_auth import bearer_secret
from hypermesh_service.tenant import require_enroll_tenant, require_tenant_id

router = APIRouter(prefix="/hypermesh/agent/identity", tags=["host-identity"])
PREFIX = "hm_msi_"


class Proof(BaseModel):
    model_config = ConfigDict(extra="forbid")
    authority_id: str = Field(
        min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$"
    )
    control_plane_id: str = Field(
        min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$"
    )
    protocol_version: Literal[1]
    device_id: uuid.UUID
    request_id: uuid.UUID
    nonce: str = Field(pattern=r"^[a-f0-9]{64}$")
    public_key: str = Field(min_length=44, max_length=44)
    issued_at: int = Field(strict=True)
    signature: str = Field(min_length=88, max_length=88, repr=False)
    next_public_key: str = Field(default="", max_length=44)


@asynccontextmanager
async def identity_session(tid, *, write):
    """Use the request-scoped session when the SQL middleware supplied one.

    These routes accept unauthenticated input. Opening a second pooled session
    while the middleware already holds one lets parallel requests exhaust the
    pool, so a second session is only opened when no request session exists.
    """
    try:
        session = get_db_session()
    except RuntimeError:
        session = None
    if session is None:
        async with transaction(tid) as fresh:
            yield fresh
        return
    try:
        await set_current_tenant_id_guc(session, tid)
        yield session
        if write:
            # Release row locks before responding; keep the tenant context for
            # the middleware's final commit.
            await session.commit()
            await set_current_tenant_id_guc(session, tid)
    except SQLAlchemyError:
        await session.rollback()
        raise HTTPException(
            503, "Machine identity storage unavailable; retry automatically"
        ) from None
    except BaseException:
        if write:
            await session.rollback()
        raise


def token_digest(secret):
    digest = hashlib.sha256(secret.encode()).hexdigest()
    return "msi:" + digest if secret.startswith(PREFIX) else digest


def configured_authorities():
    raw = os.environ.get("AIUDITOR_IDENTITY_AUTHORITIES")
    if raw:
        try:
            entries = json.loads(raw)
            if not isinstance(entries, dict) or not entries or len(entries) > 16:
                raise ValueError()
            for name, entry in entries.items():
                if (
                    not isinstance(entry, dict)
                    or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", name)
                    or not isinstance(entry.get("url"), str)
                    or not entry.get("url")
                    or not isinstance(entry.get("token"), str)
                    or not entry.get("token")
                    or not isinstance(entry.get("public_url", ""), str)
                ):
                    raise ValueError()
                for field in ("url", "public_url"):
                    value = entry.get(field)
                    if not value:
                        continue
                    parsed = urlsplit(value)
                    if (
                        not parsed.hostname
                        or parsed.username
                        or parsed.password
                        or parsed.query
                        or parsed.fragment
                    ):
                        raise ValueError()
                    if parsed.scheme != "https":
                        raise ValueError()  # Federation credentials require TLS.
            return entries
        except (ValueError, TypeError):
            raise HTTPException(503, "AIuditor authority registry is invalid") from None
    return {
        os.environ.get("AIUDITOR_ID", "local"): {
            "url": os.environ.get("AIUDITOR_SERVICE_URL", ""),
            "token": os.environ.get("AIUDITOR_INTERNAL_TOKEN", ""),
        }
    }


# Set only around the TEST job route's authentication, before dispatch.
poll_auth = ContextVar("poll_auth", default=False)


async def _local_poll_lookup(client, url, headers, payload):
    """Keep the existing in-flight allowance and a single ten-second budget."""
    log = logging.getLogger(__name__)
    try:
        async with asyncio.timeout(10):
            for delay in (0, 1, 2, 4):
                if delay:
                    await asyncio.sleep(delay)
                try:
                    reply = await client.post(url, headers=headers, json=payload)
                except httpx.ConnectError:
                    if delay == 4:
                        log.warning("TEST job poll authority exhausted")
                        raise
                    continue
                if delay:
                    log.warning("TEST job poll authority reconnected")
                return reply
    except TimeoutError:
        log.warning("TEST job poll authority timeout")
        raise httpx.ConnectTimeout("Local introspection budget expired") from None


async def authority(tenant_id, operation, payload, *, authority_id=None):
    entries = configured_authorities()
    selected = authority_id or payload.get("authority_id") or next(iter(entries))
    entry = entries.get(selected)
    if entry is None:
        raise HTTPException(403, "AIuditor is not authorized on this network")
    base = entry["url"].rstrip("/")
    token = entry["token"]
    plane = os.environ.get("HYPERMESH_CONTROL_PLANE_ID", "local")
    if not base or not token:
        raise HTTPException(503, "AIuditor identity authority is not configured")
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
            url = base + "/api/v1/aiuditor/machine/" + operation
            headers = {
                "X-Tenant-ID": str(tenant_id),
                "X-Internal-Token": token,
                "X-Control-Plane-ID": plane,
            }
            if (poll_auth.get() and operation == "introspect" and base == "http://aiuditor:8000"
                    and os.getenv("HYPERMESH_DEPLOYMENT_TIER") == "test"):
                reply = await _local_poll_lookup(client, url, headers, payload)
            else:
                reply = await client.post(url, headers=headers, json=payload)
        if reply.status_code in (400, 401, 403, 409, 410, 429):
            raise HTTPException(
                reply.status_code, "AIuditor rejected the machine credential or proof"
            )
        reply.raise_for_status()
        result = reply.json()
        if operation == "configuration" and result != {
            "authority_id": selected,
            "control_plane_id": plane,
        }:
            raise HTTPException(
                503, "AIuditor authority configuration does not match this network"
            )
        return result
    except (httpx.HTTPError, ValueError):
        raise HTTPException(
            503, "AIuditor identity authority unavailable; retry automatically"
        ) from None


# Unverified machine tokens fan out to every authority. Bound that work per
# host and per tenant: a few concurrent checks, and a budget of rejected
# tokens per minute. Devices are cheap to create, so the tenant budget keeps
# fresh per-host budgets from adding up, and a process-wide cap bounds the
# fan-out across tenants.
MISS_WINDOW = 60.0
MISS_LIMIT = 30
INFLIGHT_LIMIT = 8
TENANT_MISS_LIMIT = 120
TENANT_INFLIGHT_LIMIT = 32
GLOBAL_INFLIGHT_LIMIT = 128
_misses: dict[tuple[str, ...], deque] = {}
_inflight: dict[tuple[str, ...], int] = {}


def _over_budget(key, now, limit):
    if len(_misses) > 4096:
        for stale in [k for k, hits in _misses.items() if not hits or now - hits[-1] > MISS_WINDOW]:
            del _misses[stale]
    hits = _misses.get(key)
    if hits is None:
        return False
    while hits and now - hits[0] > MISS_WINDOW:
        hits.popleft()
    if not hits:
        del _misses[key]
        return False
    return len(hits) >= limit


async def access_allowed(tenant_id, device_id, request_id, digest):
    host = (str(tenant_id), str(device_id))
    tenant = (str(tenant_id),)
    scopes = ((host, MISS_LIMIT, INFLIGHT_LIMIT), (tenant, TENANT_MISS_LIMIT, TENANT_INFLIGHT_LIMIT))
    now = time.monotonic()
    if _inflight.get((), 0) >= GLOBAL_INFLIGHT_LIMIT or any(
        _over_budget(key, now, misses) or _inflight.get(key, 0) >= inflight
        for key, misses, inflight in scopes
    ):
        raise HTTPException(
            429, "Too many unverified machine tokens; retry shortly"
        )
    keys = (host, tenant, ())
    for key in keys:
        _inflight[key] = _inflight.get(key, 0) + 1
    try:
        allowed = await introspect_everywhere(tenant_id, device_id, request_id, digest)
    finally:
        for key in keys:
            _inflight[key] -= 1
            if not _inflight[key]:
                del _inflight[key]
    if not allowed:
        now = time.monotonic()
        for key, _, _ in scopes:
            _misses.setdefault(key, deque()).append(now)
    return allowed


async def introspect_everywhere(tenant_id, device_id, request_id, digest):
    # Each issuer owns its state. A slow or unavailable unrelated peer must
    # not delay a valid credential; cancel unfinished lookups after a match.
    async def lookup(issuer):
        return await authority(
            tenant_id,
            "introspect",
            {
                "device_id": str(device_id),
                "request_id": str(request_id),
                "digest": digest,
            },
            authority_id=issuer,
        )

    tasks = [asyncio.create_task(lookup(issuer)) for issuer in configured_authorities()]
    unavailable = False
    try:
        for task in asyncio.as_completed(tasks):
            try:
                result = await task
                if result.get("active") is True:
                    return True
            except HTTPException:
                unavailable = True
        if unavailable:
            raise HTTPException(
                503, "Machine authority unavailable; retry automatically"
            )
        return False
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class RevocationPending(HTTPException):
    """An authority could not revoke a retired host's credentials.

    partial is True when at least one authority already revoked them; the
    host can no longer be left active, so retirement continues locally.
    """

    def __init__(self, partial):
        super().__init__(
            503, "AIuditor could not revoke the host's credentials; retry retirement"
        )
        self.partial = partial


async def revoke_retired_host(tenant_id, device_id):
    """Propagate host retirement to every configured AIuditor authority.

    Each authority revokes the bound signing key with its management and
    contract credentials and disables this plane's host connections for the
    device. Raises RevocationPending if any authority fails. Returns False
    when no authority is configured: nothing could have been issued.
    """
    entries = configured_authorities()
    names = [name for name, entry in entries.items() if entry.get("url") and entry.get("token")]
    if not names:
        return False
    results = await asyncio.gather(
        *(
            authority(
                tenant_id, "revoke", {"device_id": str(device_id)}, authority_id=name
            )
            for name in names
        ),
        return_exceptions=True,
    )
    failed = sum(isinstance(result, BaseException) for result in results)
    if failed:
        raise RevocationPending(partial=failed < len(results))
    return True


async def legacy_snapshot(session, tid, device, digest):
    """Attest an enroll-token device without fabricating browser approval."""
    if device is None or (digest is not None and not hmac.compare_digest(device.device_secret_hash or "", digest)):
        raise HTTPException(401, "Invalid enrollment credential")
    shared = False
    if os.getenv("HYPERMESH_DEPLOYMENT_TIER") == "test" and os.getenv("PLANE_TEST_MANAGED_LABS"):
        from hypermesh_service import managed_lab_fixture

        shared = device.tenant_id == tid and managed_lab_fixture.matches(device)
    if not shared and not await tenant_is_active(session, tid):
        raise HTTPException(403, "Tenant is inactive")
    if device.archived_at is not None or not device.enrolled:
        raise HTTPException(410, "Host retired")
    if device.role != "host" or device.host_type != "model":
        raise HTTPException(403, "Machine signing requires a model host")
    if shared:
        from hypermesh_service import lab_controller

        # Registration checks tenant activity with the fixed owner subject.
        await lab_controller.check_authority(tid, device.id, session=session)
        return
    banned = await subject_banned(session, tid, devices=(device.id,))
    if banned:
        raise HTTPException(403, "Host is banned")


async def exchange(request, body, response, *, bind):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    tid = require_enroll_tenant(request)
    async with identity_session(tid, write=True) as session:
        device = await session.scalar(
            select(HypermeshDevice)
            .where(
                HypermeshDevice.tenant_id == tid, HypermeshDevice.id == body.device_id
            )
            .with_for_update()
        )
        if device is None:
            raise HTTPException(401, "Unknown machine identity")
        if bind:
            secret = bearer_secret(request) or ""
            if not secret.startswith("hm_dev_"):
                raise HTTPException(
                    401, "Enrollment credential required for first binding"
                )
            digest = hashlib.sha256(secret.encode()).hexdigest()
        else:
            digest = device.device_secret_hash
        registration = await session.scalar(
            select(HypermeshHostRegistration).where(
                HypermeshHostRegistration.tenant_id == tid,
                HypermeshHostRegistration.device_id == body.device_id,
            ).with_for_update()
        )
        if registration is None:
            if body.request_id != device.id:
                raise HTTPException(401, "Invalid enrollment signing context")
            await legacy_snapshot(session, tid, device, digest)
        else:
            await authenticated_snapshot(
                session, tid, digest, body, lock=True, allow_bootstrap=True
            )
        result = await authority(
            tid, "bind" if bind else "token", body.model_dump(mode="json")
        )
        # Public marker only. Keys, replay protection and token hashes belong to AIuditor.
        if registration is not None:
            registration.machine_identity = {"authority": "aiuditor", "bound": True}
    return result


@router.post("/bind")
async def bind_identity(request: Request, body: Proof, response: Response):
    return await exchange(request, body, response, bind=True)


@router.post("/token")
async def machine_token(request: Request, body: Proof, response: Response):
    return await exchange(request, body, response, bind=False)


async def runtime_identity(request, secret, claimed_device_id, *, allow_recertification=False):
    """Fresh SQL auth for running model hosts; no replica-cached revocation."""
    if allow_recertification:
        # Only the job/scorecard routes opt in, then constrain the selected job.
        request.state.recertification_only = False
    tid = require_tenant_id(request)
    machine = secret.startswith(PREFIX)
    try:
        device_id = (
            uuid.UUID(secret[len(PREFIX) :].split(".", 1)[0])
            if machine
            else claimed_device_id
        )
    except ValueError:
        raise HTTPException(401, "Invalid machine token") from None
    async with identity_session(tid, write=False) as session:
        stmt = select(HypermeshHostRegistration).where(
            HypermeshHostRegistration.tenant_id == tid
        )
        if device_id is not None:
            stmt = stmt.where(HypermeshHostRegistration.device_id == device_id)
        else:
            stmt = stmt.join(
                HypermeshDevice,
                HypermeshDevice.id == HypermeshHostRegistration.device_id,
            ).where(HypermeshDevice.device_secret_hash == token_digest(secret))
        registration = await session.scalar(stmt.execution_options(populate_existing=True))
        if registration is None:
            stmt = select(HypermeshDevice).where(HypermeshDevice.tenant_id == tid)
            if device_id is not None:
                stmt = stmt.where(HypermeshDevice.id == device_id)
            else:
                stmt = stmt.where(HypermeshDevice.device_secret_hash == token_digest(secret))
            device = await session.scalar(stmt.execution_options(populate_existing=True))
            await legacy_snapshot(session, tid, device, None if machine else token_digest(secret))
            if claimed_device_id is not None and claimed_device_id != device.id:
                raise HTTPException(403, "Machine token belongs to another host")
            if machine:
                if not await access_allowed(tid, device.id, device.id, token_digest(secret)[4:]):
                    raise HTTPException(401, "Machine token expired or revoked")
            else:
                for identity_authority in configured_authorities():
                    status = await authority(tid, "introspect", {
                        "device_id": str(device.id), "request_id": str(device.id),
                        "digest": "0" * 64,
                    }, authority_id=identity_authority)
                    if status.get("bound"):
                        raise HTTPException(401, "Use the registered machine signing identity")
            if (request.url.path.rstrip("/") == "/api/v1/hypermesh/agent/certification/sustained-result"
                    and device.path_a.get("intake_result") != "accepted"):
                raise HTTPException(403, "Host intake must be accepted before certification")
            if machine and request.url.path.rstrip("/") in (
                "/api/v1/hypermesh/agent/jobs", "/api/v1/hypermesh/agent/scorecard",
                "/api/v1/hypermesh/agent/certification/sustained-result",
            ) and (device.path_a.get("intake_result") != "accepted" or device.path_b_state != "green"):
                if not allow_recertification or device.path_a.get("intake_result") != "accepted":
                    raise HTTPException(403, "Host intake and certification must pass before workload dispatch")
                request.state.recertification_only = True
            return device.id
        body = OnboardingCheck(
            protocol_version=1,
            request_id=registration.id,
            device_id=registration.device_id,
            nonce="0" * 64,
        )
        # An old installed agent must be able to fetch the signed replacement
        # after the newer installer binds its key. This read-only door is also
        # needed after a binary rollback; it grants no workload or host changes.
        update_download = request.method == "GET" and request.url.path.rstrip("/") in (
            "/api/v1/hypermesh/agent/updates/test",
            "/api/v1/hypermesh/agent/updates/prod",
        )
        device, checked = await authenticated_snapshot(
            session, tid, token_digest(secret), body, allow_bootstrap=update_download
        )
        if request.url.path.rstrip("/") in (
            "/api/v1/hypermesh/agent/jobs",
            "/api/v1/hypermesh/agent/scorecard",
            "/api/v1/hypermesh/agent/certification/sustained-result",
        ):
            if (
                checked["path_a_state"] != "accepted"
                or checked["path_b_state"] != "green"
            ):
                if not allow_recertification or checked["path_a_state"] != "accepted":
                    raise HTTPException(
                        403,
                        "Host intake and certification must pass before workload dispatch",
                    )
                request.state.recertification_only = True
        if claimed_device_id is not None and device.id != claimed_device_id:
            raise HTTPException(403, "Machine token belongs to another host")
        return device.id


@router.get("/configuration")
async def configuration(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    tid = require_enroll_tenant(request)
    selected = request.query_params.get("authority_id") or next(
        iter(configured_authorities())
    )
    entry = configured_authorities().get(selected)
    if entry is None:
        raise HTTPException(403, "AIuditor is not authorized on this network")
    public_origin = entry.get("public_url", "").rstrip("/")
    # The relative path reaches only this plane's own AIuditor through the edge.
    # Another authority needs its public origin or the host could never renew.
    if not public_origin and selected != os.environ.get("AIUDITOR_ID", "local"):
        raise HTTPException(
            503, "AIuditor authority has no public renewal URL configured"
        )
    result = await authority(tid, "configuration", {}, authority_id=selected)
    return {**result, "renewal_url": public_origin + "/api/v1/aiuditor/machine/renew"}


@router.get("/authorities")
async def authorities(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    require_enroll_tenant(request)
    return {"authorities": list(configured_authorities())}


class ContractProof(Proof):
    contract_id: uuid.UUID


@router.post("/contract-token")
async def contract_token(request: Request, body: ContractProof, response: Response):
    response.headers["Cache-Control"] = "no-store"
    tid = require_enroll_tenant(request)
    # Enrollment authority is rechecked by the control plane before it attests
    # the proof. AIuditor checks the live contract and its connection separately.
    async with identity_session(tid, write=False) as session:
        device = await session.scalar(
            select(HypermeshDevice).where(
                HypermeshDevice.tenant_id == tid, HypermeshDevice.id == body.device_id
            )
        )
        if device is None:
            raise HTTPException(401, "Unknown host")
        await authenticated_snapshot(
            session, tid, device.device_secret_hash, body, allow_bootstrap=True
        )
    return await authority(tid, "contract-token", body.model_dump(mode="json"))
