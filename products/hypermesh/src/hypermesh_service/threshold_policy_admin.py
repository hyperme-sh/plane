"""Network administrator controls for exact certification threshold profiles."""

import asyncio
import json
from typing import Annotated
import uuid

from fastapi import APIRouter, HTTPException, Path, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from hypermesh_service import onboarding_certification as cert
from hypermesh_service.certification_shape_registry import approved_in_session
from hypermesh_service.lab_hosts import configured_network, network_admin
from hypermesh_service.lease_operator_authority import require_current_network_operator


router = APIRouter(prefix="/hypermesh/host-qualification", tags=["certification-thresholds"])
ProfileKey = Annotated[str, Path(pattern=r"^[a-f0-9]{64}$")]


class Tolerances(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    decode_lower_tolerance: float | None = Field(default=None, ge=0, lt=1)
    decode_upper_tolerance: float | None = Field(default=None, ge=0, lt=1)
    max_relative_spread: float | None = Field(default=None, ge=0, lt=2)
    thermal_slack_c: float | None = Field(default=None, ge=0, le=100)


class PolicyChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=1, max_length=512, pattern=r"\S")
    tolerances: Tolerances | None


async def latest_override(session, tenant, profile_key):
    return await session.scalar(text("""
        SELECT limits FROM hypermesh_certification_threshold_policies
        WHERE tenant_id = :tenant AND profile_sha256 = :key
          AND limits->>'source' IN ('network', 'network_clear')
        ORDER BY created_at DESC, revision DESC LIMIT 1
    """), {"tenant": tenant, "key": profile_key})


async def profile_defaults(session, tenant, profile_key):
    from hypermesh_service.sustained_certification import current_series_policy
    from hypermesh_service.native_certification import native_policy_defaults

    revisions = [current_series_policy()["revision"], native_policy_defaults()["revision"]]
    row = (await session.execute(text("""
        SELECT profile, limits FROM hypermesh_certification_threshold_policies
        WHERE tenant_id = :tenant AND profile_sha256 = :key
          AND revision = ANY(CAST(:revisions AS varchar[]))
    """), {"tenant": tenant, "key": profile_key, "revisions": revisions})).one_or_none()
    if row is None or not await approved_in_session(session, tenant, row.profile.get("hardware_shape_signature")):
        raise HTTPException(404, "Approved certification profile not found")
    return row.profile, row.limits


def public_policy(defaults, latest):
    overridden = latest if latest and latest["source"] == "network" else {}
    return {
        "policy": {key: overridden.get(key, value) for key, value in defaults.items()},
        "defaults": defaults,
        "overridden_metrics": [key for key in Tolerances.model_fields if key in overridden],
        "reason": latest.get("reason") if latest else None,
        "edit_revision": latest["revision"] if latest else defaults["revision"],
    }


@router.get("/profiles/{profile_key}/tolerances")
async def get_tolerances(request: Request, response: Response,
                         profile_key: ProfileKey):
    cert.headers(response)
    tenant, _ = await asyncio.to_thread(network_admin, request)
    async with cert.transaction(tenant) as session:
        _, defaults = await profile_defaults(session, tenant, profile_key)
        return public_policy(defaults, await latest_override(session, tenant, profile_key))


@router.put("/profiles/{profile_key}/tolerances")
async def set_tolerances(request: Request, response: Response, change: PolicyChange,
                         profile_key: ProfileKey):
    cert.headers(response)
    tenant, subject = await asyncio.to_thread(network_admin, request)
    await require_current_network_operator(request, tenant, subject, network=configured_network())
    async with cert.transaction(tenant) as session:
        await session.execute(text(
            "SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"
        ), {"lock_key": f"certification-policy:{tenant}:{profile_key}"})
        profile, defaults = await profile_defaults(session, tenant, profile_key)
        latest = await latest_override(session, tenant, profile_key)
        if change.expected_revision != public_policy(defaults, latest)["edit_revision"]:
            raise HTTPException(409, "Certification policy changed since it was read")
        revision = f"network-{uuid.uuid4()}"
        next_policy = {
            "revision": revision,
            "source": "network" if change.tolerances is not None else "network_clear",
            "changed_by": subject,
            "reason": change.reason.strip(),
        }
        if change.tolerances is not None:
            tolerances = change.tolerances.model_dump(exclude_none=True)
            if not tolerances or not tolerances.keys() <= defaults.keys() - {"source", "revision"}:
                raise HTTPException(422, "Supply at least one supported tolerance or reset to defaults")
            next_policy.update(tolerances)
        await session.execute(text("""
            INSERT INTO hypermesh_certification_threshold_policies
                (tenant_id, profile_sha256, revision, profile, limits, created_at)
            VALUES (:tenant, :key, :revision, CAST(:profile AS jsonb), CAST(:limits AS jsonb),
                    clock_timestamp())
        """), {"tenant": tenant, "key": profile_key, "revision": revision,
               "profile": json.dumps(profile), "limits": json.dumps(next_policy)})
        return public_policy(defaults, next_policy)
