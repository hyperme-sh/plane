"""Credential isolation for the internal Plane data operations."""
import os
from pathlib import Path
import secrets

from fastapi import HTTPException


STATUS = "PLANE_USER_STATUS_TOKEN"
REPLAY = "PLANE_ACL_CHECKPOINT_TOKEN"
PAYMENT = "PLANE_PAYMENT_SETTINGS_TOKEN"
RESET = "PLANE_USER_RESET_TOKEN"
KEYRING = "PLANE_ACL_KEYRING_TOKEN"
PAYER = "PLANE_PAYMENT_PAYER_TOKEN"
WEBHOOK = "PLANE_PAYMENT_WEBHOOK_TOKEN"
BUDGET = "PLANE_PAYMENT_BUDGET_TOKEN"
OUTCOMES = "PLANE_PAYMENT_READ_TOKEN"
ISSUANCE = "PLANE_AUTH_ISSUANCE_TOKEN"
WIRE = "PLANE_STORAGE_WIRE_TOKEN"
ADMIN = "PLANE_STORAGE_ADMIN_TOKEN"
DEPLOY = "PLANE_STORAGE_DEPLOY_TOKEN"
READ = "PLANE_STORAGE_READ_TOKEN"
OPERATIONS = (STATUS, REPLAY, PAYMENT, RESET, KEYRING, PAYER, WEBHOOK, BUDGET,
              OUTCOMES, ISSUANCE, WIRE, ADMIN, DEPLOY, READ)


def outcome_secret():
    value = os.getenv(OUTCOMES, "")
    filename = os.getenv(OUTCOMES + "_FILE", "")
    if not filename:
        return value if value == value.strip() else ""
    if value:
        return ""
    try:
        return Path(filename).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""


def authorize_data(request, operation, *, denied=403):
    if operation not in OPERATIONS:
        raise HTTPException(503, "Operation unavailable")
    values = {name: os.getenv(name, "").strip() for name in OPERATIONS}
    values[OUTCOMES] = outcome_secret()
    expected = values[operation]
    if not expected or list(values.values()).count(expected) != 1:
        raise HTTPException(503, "Operation unavailable")
    headers = request.headers.getlist("authorization")
    if len(headers) != 1 or not secrets.compare_digest(
        headers[0].encode(), f"Bearer {expected}".encode()
    ):
        raise HTTPException(denied, "Service credential required")
