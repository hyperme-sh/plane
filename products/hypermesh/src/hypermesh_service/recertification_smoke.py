"""Read-only observation of a host's current inventory-bound certification.

Run inside hypermesh-service. This observes accepted evidence, not a physical
qualification or proof that restart/drain acceptance scenarios were executed.
"""
from __future__ import annotations

import argparse
from datetime import UTC, datetime, timedelta
import json
import math
import os
import re
import sys
import uuid

import httpx

from hypermesh_service.host_discovery import HostDiscoveryError, enrolled_host
from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID
from hypermesh_service.post_deploy_smoke import SERVICE, SmokeFailure


def timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp needs timezone")
    return parsed.astimezone(UTC)


def assess(host, scores, *, catalog: str, after: datetime | None = None,
           now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    try:
        environment = host["observed_environment_hash"]
        accepted = timestamp(host["last_path_b_at"])
        heartbeat = timestamp(host["last_heartbeat_at"])
        expires = host.get("certification_expires_at")
        changed = timestamp(host["environment_changed_at"])
        if (not isinstance(environment, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", environment)
                or host["certified_environment_hash"] != environment
                or host["certification_fresh"] is not True or host["path_b_state"] != "green"
                or not timedelta(0) <= now - heartbeat < timedelta(minutes=2)
                or accepted > now
                or not changed <= accepted
                or (after is not None and accepted <= after)):
            raise ValueError("stale or unbound host")
        matching = []
        for row in scores:
            if (not isinstance(row, dict) or row.get("device_id") != host["id"]
                    or row.get("catalog_id") != catalog):
                continue
            recorded = timestamp(row["recorded_at"])
            rate = row.get("decode_tok_s")
            sample = row.get("sample_ms")
            if (row.get("certification_fresh") is not True or row.get("source_repo") is not None
                    or row.get("environment_hash") != environment
                    or not isinstance(rate, (int, float)) or isinstance(rate, bool)
                    or not math.isfinite(rate) or rate <= 0
                    or type(sample) is not int or sample <= 0
                    or not changed <= recorded <= now
                    or (after is not None and recorded <= after)):
                continue
            job = str(uuid.UUID(row["certification_job_id"]))
            matching.append((recorded, job, rate, sample))
        if not matching:
            raise ValueError("no matching timed evidence")
        recorded, job, rate, sample = max(matching)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        raise SmokeFailure("inventory-bound certification evidence is missing, stale or invalid") from None
    return {
        "schema": 1, "observed_at": now.isoformat(), "catalog_id": catalog,
        "environment_hash": environment, "accepted_at": accepted.isoformat(),
        "expires_at": expires, "scorecard_at": recorded.isoformat(),
        "certification_job_id": job, "decode_tok_s": rate, "sample_ms": sample,
        "physical_acceptance": False,
    }


def check(client: httpx.Client, token: str, *, host_name: str, catalog: str,
          after: datetime | None = None) -> dict:
    if not token.strip():
        raise SmokeFailure("HYPERMESH_INTERNAL_TOKEN is missing")
    headers = {"X-Internal-Token": token, "X-Tenant-ID": str(MARKETPLACE_TENANT_ID)}
    documents = []
    for path in ("devices?view=portal", "scorecards"):
        try:
            response = client.get(f"{SERVICE}/{path}", headers=headers, follow_redirects=False)
            if response.status_code != 200:
                raise SmokeFailure(f"certification read: HTTP {response.status_code}")
            document = response.json()
        except httpx.HTTPError:
            raise SmokeFailure("certification read: request failed") from None
        except ValueError:
            raise SmokeFailure("certification read: invalid JSON") from None
        if not isinstance(document, list):
            raise SmokeFailure("certification read: expected a list")
        documents.append(document)
    try:
        host = enrolled_host(documents[0], host_name)
    except HostDiscoveryError:
        raise SmokeFailure("certification read: enrolled host is missing or ambiguous") from None
    return assess(host, documents[1], catalog=catalog, after=after)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, help="existing enrolled host name")
    parser.add_argument("--catalog", required=True, help="reviewed catalog ID")
    parser.add_argument("--after", type=timestamp, help="require acceptance and sample newer than this UTC timestamp")
    args = parser.parse_args()
    try:
        with httpx.Client(timeout=5, trust_env=False) as client:
            report = check(client, os.environ.get("HYPERMESH_INTERNAL_TOKEN", ""),
                           host_name=args.host, catalog=args.catalog, after=args.after)
    except SmokeFailure as exc:
        print(f"Certification observation failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
