"""Test-only SIWE proof for the GitHub deposit-smoke actor."""

import os
import re
import time
from datetime import UTC, datetime

from eth_account import Account
from eth_account.messages import encode_defunct

BASE = "https://api.test.hyperme.sh"
DOMAIN = "portal.test.hyperme.sh"
URI = "https://portal.test.hyperme.sh"
STATEMENT = "Bind this wallet to the identified Spanopticon person. This is not a login."


class SmokeWalletError(RuntimeError):
    pass


def ensure_wallet(control, *, subject):
    """Bind only the dedicated test key through Auth's nonce/signature API."""
    if getattr(control, "base", "").rstrip("/") != BASE:
        raise SmokeWalletError("Sandbox wallet signer requires the test API")
    secret = os.environ.get("HYPERMESH_SMOKE_WALLET_PRIVATE_KEY", "")
    try:
        if not re.fullmatch(r"(?:0x)?[0-9a-fA-F]{64}", secret):
            raise ValueError
        signer = Account.from_key(secret)
    except (ValueError, TypeError):
        raise SmokeWalletError("Configure the sandbox smoke wallet secret") from None
    finally:
        del secret

    def call(method, path, body=None):
        deadline = getattr(control, "credential_deadline", None)
        remaining = 15 if deadline is None else min(15, deadline - time.monotonic())
        if remaining <= 0:
            raise SmokeWalletError(
                "Smoke session budget exhausted before wallet binding"
            )
        try:
            return control.call(method, "/auth" + path, body, timeout=remaining)
        except (RuntimeError, OSError):
            raise SmokeWalletError("Auth wallet owner unavailable") from None

    address = signer.address
    status, owner = call("GET", "/me")
    if (
        status != 200
        or not isinstance(owner, dict)
        or not subject
        or owner.get("sub") != subject
    ):
        raise SmokeWalletError("Auth did not identify the smoke actor")

    def matched(body):
        return (
            isinstance(body, dict)
            and body.get("bound") is True
            and body.get("keycloak_sub") == owner["sub"]
            and str(body.get("wallet_address") or "").lower() == address.lower()
        )

    status, body = call("GET", "/siwe/me")
    if status == 200:
        if not matched(body):
            raise SmokeWalletError(
                "Existing wallet differs; owner reconciliation required"
            )
        return
    if status != 404:
        raise SmokeWalletError("Auth wallet observation unavailable")
    status, challenge = call(
        "POST", "/siwe/nonce", {"address": signer.address, "chain_id": 84532}
    )
    try:
        if status != 200 or not isinstance(challenge, dict):
            raise ValueError
        if any(
            challenge.get(k) != v
            for k, v in {
                "domain": DOMAIN,
                "uri": URI,
                "version": "1",
                "chain_id": 84532,
                "statement": STATEMENT,
            }.items()
        ):
            raise ValueError
        nonce, stamp = challenge["nonce"], challenge["issued_at"]
        if not isinstance(nonce, str) or not re.fullmatch(r"[a-zA-Z0-9]{8,128}", nonce):
            raise ValueError
        issued = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if (
            issued.tzinfo is None
            or not -30 <= (datetime.now(UTC) - issued).total_seconds() <= 300
        ):
            raise ValueError
        expected = (
            f"{DOMAIN} wants you to sign in with your Ethereum account:\n{signer.address}\n\n"
            f"{STATEMENT}\n\nURI: {URI}\nVersion: 1\nChain ID: 84532\n"
            f"Nonce: {nonce}\nIssued At: {stamp}"
        )
        if challenge.get("message") != expected:
            raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError):
        raise SmokeWalletError(
            "Auth returned an invalid sandbox SIWE challenge"
        ) from None
    signature = signer.sign_message(encode_defunct(text=expected)).signature.to_0x_hex()
    try:
        call("POST", "/siwe/bind", {"message": expected, "signature": signature})
    except SmokeWalletError:
        pass  # Reconcile the committed owner binding after an uncertain reply.
    del signature, signer
    # Read the committed binding even after an ambiguous bind response.
    status, committed = call("GET", "/siwe/me")
    # signer address retained independently of the private signing object.
    if (
        status != 200
        or not isinstance(committed, dict)
        or committed.get("bound") is not True
        or committed.get("keycloak_sub") != owner["sub"]
        or str(committed.get("wallet_address") or "").lower() != address.lower()
    ):
        raise SmokeWalletError("Wallet binding not confirmed by Auth")
