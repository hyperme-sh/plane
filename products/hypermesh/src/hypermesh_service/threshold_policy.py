"""Versioned limits shared by certification protocols."""

import hashlib

from sqlalchemy import text

from hypermesh_service.lab_reports import canonical


def profile_key(profile):
    return hashlib.sha256(canonical(profile)).hexdigest()


async def snapshot_policy(session, tenant, profile, limits):
    values = {"tenant": tenant, "key": profile_key(profile), "revision": limits["revision"],
              "profile": canonical(profile).decode(), "limits": canonical(limits).decode()}
    await session.execute(text("""
        INSERT INTO hypermesh_certification_threshold_policies
            (tenant_id, profile_sha256, revision, profile, limits)
        VALUES (:tenant, :key, :revision, CAST(:profile AS jsonb), CAST(:limits AS jsonb))
        ON CONFLICT (tenant_id, profile_sha256, revision) DO NOTHING
    """), values)
    return (await session.execute(text("""
        SELECT defaults.limits || coalesce((
            SELECT CASE WHEN candidate.limits->>'source' = 'network'
                        THEN candidate.limits - 'changed_by' - 'reason' END
            FROM hypermesh_certification_threshold_policies AS candidate
            WHERE candidate.tenant_id = :tenant AND candidate.profile_sha256 = :key
              AND candidate.limits->>'source' IN ('network', 'network_clear')
            ORDER BY candidate.created_at DESC, candidate.revision DESC LIMIT 1
        ), '{}'::jsonb)
        FROM hypermesh_certification_threshold_policies AS defaults
        WHERE defaults.tenant_id = :tenant AND defaults.profile_sha256 = :key
          AND defaults.revision = :revision
    """), values)).scalar_one()
