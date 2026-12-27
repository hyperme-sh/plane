"""Credential isolation for the internal Plane data operations."""
import os
from pathlib import Path
import secrets

from fastapi import HTTPException


from hypermesh_service.credential_guard import MEDIA, guard_credential

SOURCE_ACCESS_ENV = "PLANE_ACL_CREDENTIAL_TOKEN"
JOURNAL_ACCESS_ENV = "PLANE_ACL_JOURNAL_TOKEN"
STATUS = "PLANE_USER_STATUS_TOKEN"
BANS = "PLANE_USER_BANS_TOKEN"
HOST_SETUP = "PLANE_USER_HOST_SETUP_TOKEN"
BAN_WRITE = "PLANE_USER_BAN_WRITE_TOKEN"
REPLAY = "PLANE_ACL_CHECKPOINT_TOKEN"
PAYMENT = "PLANE_PAYMENT_SETTINGS_TOKEN"
RESET = "PLANE_USER_RESET_TOKEN"
KEYRING = "PLANE_ACL_KEYRING_TOKEN"
PAYER = "PLANE_PAYMENT_PAYER_TOKEN"
WEBHOOK = "PLANE_PAYMENT_WEBHOOK_TOKEN"
BUDGET = "PLANE_PAYMENT_BUDGET_TOKEN"
HISTORY = "PLANE_PAYMENT_HISTORY_TOKEN"
USAGE = "PLANE_PAYMENT_USAGE_TOKEN"
OUTCOMES = "PLANE_PAYMENT_READ_TOKEN"
ISSUANCE = "PLANE_AUTH_ISSUANCE_TOKEN"
SOCIAL = "PLANE_SOCIAL_GRANTS_TOKEN"
WIRE = "PLANE_STORAGE_WIRE_TOKEN"
STREAMS = "PLANE_STORAGE_STREAM_TOKEN"
ADMIN = "PLANE_STORAGE_ADMIN_TOKEN"
DEPLOY = "PLANE_STORAGE_DEPLOY_TOKEN"
READ = "PLANE_STORAGE_READ_TOKEN"
ROOM_EVENTS = "PLANE_ROOM_EVENTS_TOKEN"
MARKETPLACE = "PLANE_MARKETPLACE_TOKEN"
AI = "PLANE_AI_TOKEN"
AI_PURCHASE = "PLANE_AI_PURCHASE_TOKEN"
AI_EVENTS = "PLANE_AI_EVENTS_TOKEN"
TURN_EVENTS = "PLANE_TURN_EVENTS_TOKEN"
USER_STARTUP = "PLANE_USER_STARTUP_TOKEN"
ACL_STARTUP = "PLANE_ACL_STARTUP_TOKEN"
ACL_CREATED = "PLANE_ACL_USER_CREATED_TOKEN"
ACL_POLICY_READ = "PLANE_ACL_POLICY_READ_TOKEN"
ACL_POLICY_WRITE = "PLANE_ACL_POLICY_WRITE_TOKEN"
ACL_LANES = "PLANE_ACL_LANES_TOKEN"
TENANT_SWITCH = "PLANE_USER_TENANT_SWITCH_TOKEN"
USER_MEMBERSHIP = "PLANE_USER_MEMBERSHIP_TOKEN"
USER_MEMBERSHIP_WRITE = "PLANE_USER_MEMBERSHIP_WRITE_TOKEN"
OPERATIONS = (AI, AI_PURCHASE, AI_EVENTS, TURN_EVENTS, HISTORY, USAGE, TENANT_SWITCH, USER_MEMBERSHIP_WRITE, USER_MEMBERSHIP, ACL_LANES, ACL_POLICY_READ, ACL_POLICY_WRITE, ACL_CREATED, STATUS, BANS, HOST_SETUP, BAN_WRITE, REPLAY, PAYMENT, RESET, KEYRING, PAYER, WEBHOOK, BUDGET,
              OUTCOMES, ISSUANCE, SOCIAL, WIRE, STREAMS, ADMIN, DEPLOY, READ, SOURCE_ACCESS_ENV,
              JOURNAL_ACCESS_ENV, MEDIA, ROOM_EVENTS, MARKETPLACE, USER_STARTUP, ACL_STARTUP)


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
    expected = outcome_secret() if operation == OUTCOMES else os.getenv(operation, "").strip()
    if not expected:
        raise HTTPException(503, "Operation unavailable")
    guard_credential(expected, operation)
    headers = request.headers.getlist("authorization")
    if len(headers) != 1 or not secrets.compare_digest(
        headers[0].encode(), f"Bearer {expected}".encode()
    ):
        raise HTTPException(denied, "Service credential required")
