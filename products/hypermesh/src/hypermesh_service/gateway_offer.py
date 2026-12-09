"""Explicit withdrawal of one stale sandbox smoke offer through its renter API."""

import time
import uuid

BASE = "https://api.test.hyperme.sh"


class OfferWithdrawalError(RuntimeError):
    pass


def withdraw_offer(control, *, lease_id, subject, device_id):
    """Use the existing renter credential; never acquire operator privileges."""
    try:
        valid_id = str(uuid.UUID(lease_id)) == lease_id
    except (ValueError, TypeError, AttributeError):
        valid_id = False
    tenant = getattr(control, "tenant_id", "")
    if (
        getattr(control, "base", "").rstrip("/") != BASE
        or not valid_id
        or not tenant
        or not subject
        or not device_id
    ):
        raise OfferWithdrawalError("Invalid sandbox offer withdrawal target")
    path = f"/api/v1/hypermesh/leases/{lease_id}"

    def call(method, suffix="", body=None):
        deadline = getattr(control, "credential_deadline", None)
        timeout = 15 if deadline is None else min(15, deadline - time.monotonic())
        if timeout <= 0:
            raise OfferWithdrawalError(
                "Smoke session budget exhausted during withdrawal"
            )
        try:
            return control.call(method, path + suffix, body, timeout=timeout)
        except (RuntimeError, OSError):
            raise OfferWithdrawalError(
                "Offer owner unavailable during withdrawal"
            ) from None

    def matched(row):
        return isinstance(row, dict) and all(
            row.get(k) == v
            for k, v in {
                "id": lease_id,
                "tenant_id": tenant,
                "renter_user_id": subject,
                "device_id": device_id,
            }.items()
        )

    status, before = call("GET")
    if status != 200 or not matched(before) or before.get("status") != "offered":
        raise OfferWithdrawalError(
            "Named lease is not this actor's unpaid offer on the smoke host"
        )
    # The API authenticates the renter and atomically claims only OFFERED.
    # A concurrent payment wins or loses that same claim; no operator token is used.
    try:
        call("POST", "/close", {})
    except OfferWithdrawalError:
        pass  # An uncertain reply requires a committed owner read.
    status, after = call("GET")
    if (
        status != 200
        or not matched(after)
        or after.get("status") != "refunded"
        or not after.get("ended_at")
    ):
        raise OfferWithdrawalError(
            "Offer withdrawal not confirmed; no new payment attempted"
        )
