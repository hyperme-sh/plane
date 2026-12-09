"""Load one hypermesh-bench decode result into a scorecard.

hypermesh-bench@6698404 publishes no signature file, no public key, and no
signature field. This command does not invent one. A file that claims a
signature is rejected. The one published result is also rejected when its
bytes are not the file committed at that path.

Imports are explicit and require the current enrolled device ID. Results
predating that enrollment cannot certify a replacement registration. Startup
does not attach historical benchmark evidence to a physical host.

    python -m hypermesh_service.bench_import \\
      --device-id "$DEVICE_ID" \\
      --file results/agx64-1/llama-3.1-8b-q4/20260924-v0.5.0-mode30w.json \\
      --source-repo FyberLabs/hypermesh-bench \\
      --source-commit 6698404eaf06c8f58f8807613e2ffb8a54bca077 \\
      --source-path results/agx64-1/llama-3.1-8b-q4/20260924-v0.5.0-mode30w.json

``DATABASE_URL`` is the same variable hypermesh-service already uses. The
command does not fetch the file.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import uuid
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from hypermesh_service.catalog_pack import oci_repo_digest
from hypermesh_service.persist import SqlPersistSession, resolve_persist
from hypermesh_service.scorecard import record_scorecard
from hypermesh_service.seed import (
    MARKETPLACE_TENANT_ID,
)

BENCH_SCHEMA = "hypermesh-bench/decode-bench/v1"
PUBLISHED_COMMIT = "6698404eaf06c8f58f8807613e2ffb8a54bca077"
PUBLISHED_PATH = "results/agx64-1/llama-3.1-8b-q4/20260924-v0.5.0-mode30w.json"
PUBLISHED_REPO = "FyberLabs/hypermesh-bench"
PUBLISHED_SHA256 = "fdf247d1be9a24606a87feafd790525fb73f5ab3f336865e14fd640cc3158d85"
_SIGNATURE_KEYS = frozenset({"signature", "sig", "signatures"})
_PINNED_NAME = "20260924-v0.5.0-mode30w.json"
logger = logging.getLogger(__name__)


class BenchImportError(Exception):
    """The file is not a bench result this command can store."""


def _published_rate(median: object) -> float:
    try:
        number = Decimal(str(median))
    except Exception as exc:
        raise BenchImportError("decode median is not a number") from exc
    if not number.is_finite() or number <= 0:
        raise BenchImportError("decode median is not a finite positive number")
    return float(number.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _median_ms(runs: object) -> int | None:
    if not isinstance(runs, list):
        return None
    samples: list[float] = []
    for run in runs:
        if not isinstance(run, dict):
            continue
        raw = run.get("predicted_ms")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            samples.append(float(raw))
    if not samples:
        return None
    samples.sort()
    mid = samples[len(samples) // 2]
    return max(1, int(round(mid)))


def pinned_bench_bytes() -> bytes:
    """Bytes of the packaged example with operator paths redacted."""

    path = Path(__file__).resolve().parent / "data" / _PINNED_NAME
    return path.read_bytes()


def import_bench_result(
    store,
    raw: bytes,
    *,
    source_repo: str,
    source_commit: str,
    source_path: str,
    tenant_id: uuid.UUID = MARKETPLACE_TENANT_ID,
    device_id: uuid.UUID,
):
    """Store one result.

    The same repo, commit, and path is a no-op. The same file sha256 is a
    no-op even when the path differs. This does not set ``certified``.
    """

    repo = source_repo.strip()
    commit = source_commit.strip()
    path = source_path.strip()
    if not repo or not commit or not path:
        raise BenchImportError("source repo, commit, and path are required")
    digest = hashlib.sha256(raw).hexdigest()
    pinned = (
        PUBLISHED_SHA256
        if (repo, commit, path) == (PUBLISHED_REPO, PUBLISHED_COMMIT, PUBLISHED_PATH)
        else None
    )
    if pinned is not None and digest != pinned:
        raise BenchImportError("published bench file bytes do not match")
    try:
        body = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise BenchImportError("bench file is not JSON") from exc
    if not isinstance(body, dict):
        raise BenchImportError("bench file is not an object")
    if _SIGNATURE_KEYS.intersection(body):
        raise BenchImportError(
            "hypermesh-bench publishes no key; a claimed signature cannot be checked"
        )
    cards = list(store.scorecards_for(tenant_id).values())
    existing = next(
        (
            row
            for row in cards
            if row.source_repo == repo
            and row.source_commit == commit
            and row.source_path == path
        ),
        None,
    )
    if existing is not None:
        if existing.device_id != device_id:
            raise BenchImportError("bench belongs to another enrollment identity")
        if existing.content_sha256 and existing.content_sha256 != digest:
            raise BenchImportError("stored bench file does not match these bytes")
        return existing
    same_bytes = next((row for row in cards if row.content_sha256 == digest), None)
    if same_bytes is not None:
        if same_bytes.device_id != device_id:
            raise BenchImportError("bench belongs to another enrollment identity")
        return same_bytes
    if body.get("schema") != BENCH_SCHEMA:
        raise BenchImportError(f"unsupported bench schema: {body.get('schema')}")
    device = store.devices_for(tenant_id).get(device_id)
    if device is None or not device.enrolled or device.archived_at is not None:
        raise BenchImportError("target host is not enrolled")
    catalog_id = str(body.get("catalog_id") or "").strip()
    image = body.get("image") if isinstance(body.get("image"), dict) else {}
    image_ref = oci_repo_digest(str(image.get("ref") or ""))
    if not image_ref:
        raise BenchImportError("image.ref is not an OCI repo digest")
    summary = body.get("summary") if isinstance(body.get("summary"), dict) else {}
    rate = _published_rate(summary.get("decode_tok_s_median"))
    model = body.get("model") if isinstance(body.get("model"), dict) else {}
    file_hash = str(model.get("sha256") or "").strip().lower()
    if len(file_hash) != 64:
        raise BenchImportError("model.sha256 is missing")
    llama = body.get("llama_cpp") if isinstance(body.get("llama_cpp"), dict) else {}
    host_version = str(llama.get("version") or "").strip()
    if not host_version:
        raise BenchImportError("llama_cpp.version is missing")
    lease = (
        body.get("lease_config_reference")
        if isinstance(body.get("lease_config_reference"), dict)
        else {}
    )
    runtime = str(lease.get("runtime") or "").strip() or "nvidia"
    stamp = body.get("timestamp") if isinstance(body.get("timestamp"), dict) else {}
    raw_time = str(stamp.get("end_iso") or stamp.get("start_iso") or "").strip()
    try:
        recorded_at = datetime.fromisoformat(raw_time)
    except ValueError as exc:
        raise BenchImportError("timestamp is missing") from exc
    if recorded_at.tzinfo is None:
        raise BenchImportError("timestamp must include a timezone")
    created_at = device.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=recorded_at.tzinfo)
    if recorded_at < created_at:
        raise BenchImportError("bench predates this enrollment identity")
    return record_scorecard(
        store,
        tenant_id,
        device,
        catalog_id=catalog_id,
        image_hash="sha256:" + file_hash,
        runtime=runtime,
        prompt_pack="thin-v1",
        sample_ms=_median_ms(body.get("runs")),
        decode_tok_s=rate,
        sustained=True,
        thermal_c=None,
        image_ref=image_ref,
        host_version=host_version,
        source_repo=repo,
        source_commit=commit,
        source_path=path,
        content_sha256=digest,
        recorded_at=recorded_at,
        tag_catalog=False,
        certification_evidence=False,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", required=True, help="Local bench JSON. Not fetched.")
    parser.add_argument("--source-repo", required=True)
    parser.add_argument("--source-commit", required=True)
    parser.add_argument("--source-path", required=True)
    parser.add_argument("--device-id", required=True, type=uuid.UUID)
    args = parser.parse_args(argv)
    path = Path(args.file)
    if not path.is_file():
        raise SystemExit(f"bench file not found: {path}")
    from hypermesh_service.store import new_seeded_store

    persist = resolve_persist(True)
    if not isinstance(persist, SqlPersistSession):
        raise SystemExit("DATABASE_URL must point at the Hypermesh database")
    store = new_seeded_store(persist)
    row = import_bench_result(
        store,
        path.read_bytes(),
        source_repo=args.source_repo,
        source_commit=args.source_commit,
        source_path=args.source_path,
        device_id=args.device_id,
    )
    catalog = store.catalog_for(row.tenant_id)[row.catalog_id]
    print(
        f"scorecard {row.id} device {row.device_id} "
        f"decode_tok_s={row.decode_tok_s} catalog_tokens_per_sec={catalog.tokens_per_sec}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
