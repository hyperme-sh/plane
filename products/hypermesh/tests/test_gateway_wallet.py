import copy
from datetime import UTC, datetime, timedelta

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct
from hypermesh_service import gateway_wallet as wallet

KEY = "0x" + "12" * 32
ADDRESS = Account.from_key(KEY).address


class Control:
    base = wallet.BASE

    def __init__(self):
        self.bound = None
        self.calls = []
        self.fault = None
        self.lost_reply = False

    def call(self, method, path, body=None, *, timeout=60):
        self.calls.append((method, path))
        assert 0 < timeout <= 15
        if path.endswith("/auth/me"):
            return 200, {"sub": "actor"}
        if path.endswith("/siwe/me"):
            return (200, copy.deepcopy(self.bound)) if self.bound else (404, {})
        if path.endswith("/nonce"):
            stamp = datetime.now(UTC).isoformat()
            message = f"{wallet.DOMAIN} wants you to sign in with your Ethereum account:\n{ADDRESS}\n\n{wallet.STATEMENT}\n\nURI: {wallet.URI}\nVersion: 1\nChain ID: 84532\nNonce: abcdef1234567890\nIssued At: {stamp}"
            if self.fault == "chain":
                message = message.replace("84532", "8453")
            if self.fault == "purpose":
                message = message.replace(wallet.STATEMENT, "Authorize a transfer")
            if self.fault == "address":
                message = message.replace(ADDRESS, Account.create().address)
            if self.fault == "origin":
                message = message.replace(wallet.DOMAIN, "evil.example")
            if self.fault == "stale":
                stamp = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
            return 200, {
                "nonce": "abcdef1234567890",
                "issued_at": stamp,
                "message": message,
                "domain": wallet.DOMAIN,
                "uri": wallet.URI,
                "version": "1",
                "chain_id": 84532,
                "statement": wallet.STATEMENT,
            }
        if path.endswith("/bind"):
            assert (
                Account.recover_message(
                    encode_defunct(text=body["message"]), signature=body["signature"]
                )
                == ADDRESS
            )
            self.bound = {
                "bound": True,
                "keycloak_sub": "actor",
                "wallet_address": ADDRESS,
            }
            if self.lost_reply:
                raise OSError("private transport body")
            return 200, copy.deepcopy(self.bound)
        raise AssertionError(path)


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setenv("HYPERMESH_SMOKE_WALLET_PRIVATE_KEY", KEY)


@pytest.mark.parametrize("lost_reply", [False, True])
def test_real_signature_and_committed_owner_read(lost_reply):
    control = Control()
    control.lost_reply = lost_reply
    wallet.ensure_wallet(control, subject="actor")
    assert control.calls[-1] == ("GET", "/auth/siwe/me")
    before = len(control.calls)
    wallet.ensure_wallet(control, subject="actor")
    assert len(control.calls) == before + 2  # No rebind or second nonce.


@pytest.mark.parametrize("fault", ["chain", "purpose", "address", "origin", "stale"])
def test_refuse_unsafe_challenge_before_signing(fault):
    control = Control()
    control.fault = fault
    with pytest.raises(wallet.SmokeWalletError, match="invalid sandbox SIWE challenge"):
        wallet.ensure_wallet(control, subject="actor")
    assert not any(p.endswith("/bind") for _, p in control.calls)


@pytest.mark.parametrize(
    "bound",
    [
        {"bound": True, "keycloak_sub": "other", "wallet_address": ADDRESS},
        {
            "bound": True,
            "keycloak_sub": "actor",
            "wallet_address": Account.create().address,
        },
    ],
)
def test_never_replace_another_binding(bound):
    control = Control()
    control.bound = bound
    with pytest.raises(wallet.SmokeWalletError, match="reconciliation"):
        wallet.ensure_wallet(control, subject="actor")
    assert not any(m == "POST" for m, _ in control.calls)


def test_missing_key_and_foreign_api_refused_before_owner_calls(monkeypatch):
    control = Control()
    monkeypatch.delenv("HYPERMESH_SMOKE_WALLET_PRIVATE_KEY")
    with pytest.raises(wallet.SmokeWalletError, match="secret"):
        wallet.ensure_wallet(control, subject="actor")
    control.base = "https://api.hyperme.sh"
    with pytest.raises(wallet.SmokeWalletError, match="test API"):
        wallet.ensure_wallet(control, subject="actor")
    assert not control.calls


def test_refuse_another_actor_before_wallet_proof():
    control = Control()
    with pytest.raises(wallet.SmokeWalletError, match="identify the smoke actor"):
        wallet.ensure_wallet(control, subject="someone-else")
    assert control.calls == [("GET", "/auth/me")]


def test_expired_session_does_not_start_wallet_binding():
    control = Control()
    control.credential_deadline = 0
    with pytest.raises(wallet.SmokeWalletError, match="budget exhausted"):
        wallet.ensure_wallet(control, subject="actor")
    assert not control.calls
