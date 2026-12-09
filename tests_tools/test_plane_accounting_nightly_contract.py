import base64
from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from controlplane_accounting import AccountingError, Scope
from fastapi import HTTPException

CASES = Path(__file__).resolve().parents[1] / 'products/hypermesh/nightly/test_neutral_accounting.py'
contract = runpy.run_path(str(CASES))
CONFIG = dict(tenant_id='tenant', renter_id='renter', organization_id='org-a', other_organization_id='org-b')


def test_nightly_requires_the_disposable_ticket_key(monkeypatch, tmp_path):
    key = tmp_path / 'key'
    key.write_bytes(base64.b64encode(bytes(range(32))))
    monkeypatch.setenv('HYPERMESH_TICKET_ED25519_PRIVATE_KEY_FILE', str(key))
    for name in ('HYPERMESH_TICKET_ED25519_PRIVATE_KEY', 'HYPERMESH_TICKET_HMAC_KEY',
                 'HYPERMESH_TICKET_HMAC_KEY_SECRET_FILE', 'HYPERMESH_DEV'):
        monkeypatch.delenv(name, raising=False)
    contract['require_fixture_signing']()
    monkeypatch.setenv('HYPERMESH_TICKET_ED25519_PRIVATE_KEY', 'private-placeholder')
    with pytest.raises(RuntimeError, match='^plane-accounting-ticket-signing-unavailable$'):
        contract['require_fixture_signing']()


@pytest.mark.asyncio
async def test_http_readiness_reads_balance_for_every_scope():
    quota = SimpleNamespace(available=SimpleNamespace(unit='milliseconds'))
    backend = SimpleNamespace(balance=AsyncMock(return_value=quota))
    await contract['require_http_accounting'](backend, CONFIG)
    assert [call.args for call in backend.balance.await_args_list] == [
        (Scope('tenant', subject), 'milliseconds') for subject in ('renter', 'org:org-a', 'org:org-b')
    ]
    backend.balance.side_effect = AccountingError('unavailable')
    with pytest.raises(RuntimeError, match='^plane-accounting-http-balance-unavailable$'):
        await contract['require_http_accounting'](backend, CONFIG)


def test_competing_http_offers_distinguish_service_refusal_from_conflict():
    validate = contract['require_one_offer']
    validate([('replica', 'lease'), HTTPException(409)], 'http')
    with pytest.raises(RuntimeError, match='^plane-accounting-http-offer-unavailable$'):
        validate([HTTPException(503), HTTPException(503)], 'http')
    with pytest.raises(AssertionError):
        validate([('replica-a', 'first'), ('replica-b', 'second')], 'http')
