"""Offer-time provenance for the actual fixed-hour rule and catalog throughput."""
import hashlib
import json
import math

# This is the rule used by lease_amount_cents, not the separate pool-price engine.
LEASE_RULESET_VERSION = "lease-fixed-hour/v1"


def throughput_version(entry):
    if entry is None or entry.tokens_per_sec is None or not math.isfinite(entry.tokens_per_sec) or entry.tokens_per_sec <= 0:
        return None
    # Content-address the selected catalog throughput mapping. Changes to a
    # later catalog row cannot rewrite the version on an existing lease.
    mapping = {key: getattr(entry, key) for key in (
        "id", "class_id", "file_hash", "image_ref", "quant", "runtime",
        "advertised_context", "tokens_per_sec")}
    digest = hashlib.sha256(json.dumps(mapping, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    return "catalog-throughput/v1:" + digest
