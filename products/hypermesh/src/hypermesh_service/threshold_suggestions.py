"""Advisory comparisons for comparable completed certification jobs."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
import json
from types import SimpleNamespace
from statistics import median


@dataclass(frozen=True)
class SeriesRun:
    job_id: str
    host_id: str
    completed_at: datetime
    median_rate: float
    spread: float
    reference_rate: float
    thermal_c: float | None
    reference_thermal_c: float | None

    @property
    def decode_shortfall(self):
        return max(0.0, 1 - self.median_rate / self.reference_rate)

    @property
    def relative_spread(self):
        return self.spread / self.median_rate

    @property
    def thermal_excess(self):
        if self.thermal_c is None or self.reference_thermal_c is None:
            return None
        return max(0.0, self.thermal_c - self.reference_thermal_c)

    def passes(self, limits):
        thermal = self.thermal_excess
        return (
            self.median_rate >= self.reference_rate * (1 - limits["decode_lower_tolerance"])
            and self.spread <= self.median_rate * limits["max_relative_spread"]
            and (thermal is None or thermal <= limits["thermal_slack_c"])
        )


@dataclass(frozen=True)
class NativeRun:
    job_id: str
    host_id: str
    completed_at: datetime
    minimum: float
    maximum: float
    reference_rate: float

    @property
    def decode_shortfall(self):
        return max(0.0, float(1 - Decimal(str(self.minimum)) / Decimal(str(self.reference_rate))))

    @property
    def decode_upper_excess(self):
        return max(0.0, float(Decimal(str(self.maximum)) / Decimal(str(self.reference_rate)) - 1))

    def passes(self, limits):
        from hypermesh_service.envelope_band import within_class_band

        return all(within_class_band(
            decode_tok_s=rate, thermal_c=None,
            envelope=SimpleNamespace(decode_tok_s=self.reference_rate, thermal_c=None),
            tolerance=limits["decode_lower_tolerance"], upper_tolerance=limits["decode_upper_tolerance"],
        ).ok for rate in (self.minimum, self.maximum))


def native_calibration_summary(device, job):
    from hypermesh_service.native_certification import PROTOCOL, VULKAN_PROTOCOL, native_policy_defaults
    from hypermesh_service.threshold_policy import profile_key

    saved = getattr(job, "certification_evidence", None) or {}
    summary = saved.get("native_calibration")
    if not summary or not job.result_effects_completed_at or job.status not in {"passed", "failed"}:
        return None
    profile = summary["profile"]
    shape = profile.get("hardware_shape_signature")
    protocol = profile.get("measurement_protocol")
    if (protocol not in {PROTOCOL, VULKAN_PROTOCOL} or not shape
            or shape != device.hardware_shape_signature or profile["class_id"] != device.class_id
            or not job.environment_hash or job.environment_hash != device.observed_environment_hash
            or (device.environment_changed_at and job.created_at < device.environment_changed_at)):
        return None
    return {**summary, "protocol": protocol, "profile_key": profile_key(profile),
            "assigned_limits": job.certification_policy or native_policy_defaults()}


def suggest_series_limits(runs, active_limits):
    """Use each host's median across UTC days and require two repeated hosts."""
    daily = {}
    for run in sorted(runs, key=lambda item: (item.completed_at, item.job_id)):
        daily[run.host_id, run.completed_at.astimezone(UTC).date()] = run
    by_host = defaultdict(list)
    for run in daily.values():
        by_host[run.host_id].append(run)
    repeated = {host: samples for host, samples in by_host.items() if len(samples) >= 2}
    result = {
        "run_count": len(daily),
        "host_count": len(by_host),
        "repeated_host_count": len(repeated),
        "source_job_ids": [run.job_id for run in daily.values()],
        "status": "insufficient_coverage",
        "changes": {},
        "replay": None,
    }
    if len(repeated) < 2:
        return result

    candidates = {}
    for key, attribute in (("decode_lower_tolerance", "decode_shortfall"),
                           ("decode_upper_tolerance", "decode_upper_excess"),
                           ("max_relative_spread", "relative_spread"),
                           ("thermal_slack_c", "thermal_excess")):
        if key not in active_limits:
            continue
        host_medians = []
        for samples in repeated.values():
            values = [value for run in samples if (value := getattr(run, attribute)) is not None]
            if len(values) >= 2:
                host_medians.append(median(values))
        if len(host_medians) >= 2:
            candidate = max(host_medians)
            if key not in {"decode_lower_tolerance", "decode_upper_tolerance"} or candidate < 1:
                candidates[key] = candidate

    proposal = {**active_limits, **candidates}
    old_passes = [run.passes(active_limits) for run in daily.values()]
    new_passes = [run.passes(proposal) for run in daily.values()]
    return {
        **result,
        "status": "advisory",
        "changes": {key: {"active": active_limits[key], "suggested": value}
                    for key, value in candidates.items()},
        "replay": {
            "pass_to_fail": sum(old and not new for old, new in zip(old_passes, new_passes, strict=True)),
            "fail_to_pass": sum(not old and new for old, new in zip(old_passes, new_passes, strict=True)),
        },
    }


def series_cohort_key(device, job, summary):
    from hypermesh_service.sustained_certification import series_policy_profile

    reference = summary.get("class_reference")
    if reference is None:
        return None
    return (*series_policy_profile(device, job.lab_binding).values(), reference["revision"])


def cohort_digest(cohort):
    from hypermesh_service.onboarding_certification import sha

    return sha(cohort)


async def recent_suggestions(session, tenant, keys, now):
    from datetime import timedelta

    from sqlalchemy import text

    if not keys:
        return {}
    rows = await session.execute(text("""
        SELECT cohort_sha256, calculated_at, suggestion
        FROM hypermesh_certification_threshold_suggestions
        WHERE tenant_id = :tenant AND cohort_sha256 = ANY(CAST(:keys AS varchar[]))
          AND calculated_at BETWEEN :since AND :now
    """), {"tenant": tenant, "keys": keys, "since": now - timedelta(minutes=15), "now": now})
    return {key: {**suggestion, "calculated_at": calculated_at}
            for key, calculated_at, suggestion in rows}


async def refresh_series_suggestions(tenant, now):
    from datetime import timedelta

    from sqlalchemy import select, text

    from hypermesh_service.certification_admin import series_calibration_summary
    from hypermesh_service.models import HypermeshDevice, HypermeshJob
    from hypermesh_service.onboarding_certification import transaction
    from hypermesh_service.sustained_certification import SERIES_PROTOCOL, current_series_policy, series_policy_key
    from hypermesh_service.native_certification import PROTOCOL, VULKAN_PROTOCOL, native_policy_defaults

    job, device = HypermeshJob, HypermeshDevice
    query = select(device, job).join(
        job, (job.device_id == device.id) & (job.tenant_id == device.tenant_id),
    ).where(
        job.tenant_id == tenant, device.enrolled.is_(True), device.archived_at.is_(None),
        job.kind == "compact_cert",
        (job.suite_id == SERIES_PROTOCOL) | job.runtime.in_((PROTOCOL, VULKAN_PROTOCOL)),
        job.result_effects_completed_at.is_not(None),
        job.completed_at.between(now - timedelta(days=30), now),
    ).order_by(job.completed_at.desc(), job.id.desc()).limit(2001)
    async with transaction(tenant) as session:
        rows = (await session.execute(query)).all()
    if len(rows) > 2000:
        return {}
    cohorts = defaultdict(list)
    profiles = {}
    for device_row, job_row in rows:
        native = native_calibration_summary(device_row, job_row)
        if native:
            key = native["profile_key"], native["reference_rate"]
            profiles[key] = native["profile_key"]
            cohorts[key].append(NativeRun(str(job_row.id), str(device_row.id), job_row.completed_at,
                                          native["min_tok_s"], native["max_tok_s"], native["reference_rate"]))
            continue
        summary = series_calibration_summary(device_row, job_row)
        key = series_cohort_key(device_row, job_row, summary) if summary else None
        if key is None:
            continue
        profiles[key] = series_policy_key(device_row, job_row.lab_binding)
        saved = job_row.certification_evidence
        measurement = summary["measurement_summary"]
        cohorts[key].append(SeriesRun(
            str(job_row.id), str(device_row.id), job_row.completed_at,
            measurement["median_tok_s"], measurement["spread_tok_s"],
            summary["class_reference"]["decode_tok_s"], saved["result"].get("thermal_c"),
            saved["class_reference"].get("thermal_c"),
        ))
    if not profiles:
        return {}
    async with transaction(tenant) as session:
        overrides = dict((await session.execute(text("""
            SELECT DISTINCT ON (profile_sha256) profile_sha256, limits
            FROM hypermesh_certification_threshold_policies
            WHERE tenant_id = :tenant AND profile_sha256 = ANY(CAST(:keys AS varchar[]))
              AND limits->>'source' IN ('network', 'network_clear')
            ORDER BY profile_sha256, created_at DESC, revision DESC
        """), {"tenant": tenant, "keys": list(set(profiles.values()))})).tuples().all())
    active = {key: limits for key, limits in overrides.items() if limits["source"] == "network"}
    defaults = current_series_policy()
    suggestions = []
    for key, runs in cohorts.items():
        protocol_defaults = native_policy_defaults() if isinstance(runs[0], NativeRun) else defaults
        suggestion = suggest_series_limits(runs, {**protocol_defaults, **active.get(profiles[key], {})})
        suggestions.append({"tenant": tenant, "key": cohort_digest(key),
                            "now": now, "suggestion": json.dumps(suggestion)})
    async with transaction(tenant) as session:
        await session.execute(text("""
            INSERT INTO hypermesh_certification_threshold_suggestions
                (tenant_id, cohort_sha256, calculated_at, suggestion)
            VALUES (:tenant, :key, :now, CAST(:suggestion AS jsonb))
            ON CONFLICT (tenant_id, cohort_sha256) DO UPDATE
            SET calculated_at = EXCLUDED.calculated_at, suggestion = EXCLUDED.suggestion
            WHERE hypermesh_certification_threshold_suggestions.calculated_at < EXCLUDED.calculated_at
        """), suggestions)
