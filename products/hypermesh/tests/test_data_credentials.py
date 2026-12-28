from types import SimpleNamespace
from secrets import token_hex

from fastapi import HTTPException
import pytest
from starlette.datastructures import Headers

from hypermesh_service import data_credentials as credentials


@pytest.fixture
def tokens(monkeypatch):
    monkeypatch.delenv(credentials.OUTCOMES + "_FILE", raising=False)
    values = {name: token_hex(32) for name in credentials.OPERATIONS}
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    return values


def request(token, copies=1):
    header = (b"authorization", f"Bearer {token}".encode())
    return SimpleNamespace(headers=Headers(raw=[header] * copies))


@pytest.mark.parametrize("operation", credentials.OPERATIONS)
def test_operation_requires_one_exclusive_token(operation, tokens, monkeypatch):
    token = tokens[operation]
    credentials.authorize_data(request(token), operation)
    other = credentials.READ if operation != credentials.READ else credentials.ADMIN
    for invalid in (request(token, 0), request(token, 2), request(tokens[other])):
        with pytest.raises(HTTPException) as error:
            credentials.authorize_data(invalid, operation)
        assert error.value.status_code == 403
    monkeypatch.setenv(other, token)
    for name in (operation, other):
        with pytest.raises(HTTPException) as error:
            credentials.authorize_data(request(token), name)
        assert error.value.status_code == 503
        assert token not in error.value.detail


def test_outcome_file_is_checked_against_other_operations(tokens, monkeypatch, tmp_path):
    path = tmp_path / "read"
    monkeypatch.setenv(credentials.OUTCOMES + "_FILE", str(path))
    token = tokens[credentials.OUTCOMES]
    path.write_text(token + "\n")
    with pytest.raises(HTTPException):
        credentials.authorize_data(request(token), credentials.OUTCOMES)
    monkeypatch.delenv(credentials.OUTCOMES)
    credentials.authorize_data(request(token), credentials.OUTCOMES)
    shared = tokens[credentials.WEBHOOK]
    path.write_text(shared)
    for name in (credentials.OUTCOMES, credentials.WEBHOOK):
        with pytest.raises(HTTPException) as error:
            credentials.authorize_data(request(shared), name)
        assert error.value.status_code == 503
    path.unlink()
    with pytest.raises(HTTPException) as error:
        credentials.authorize_data(request(token), credentials.OUTCOMES)
    assert error.value.status_code == 503
    with pytest.raises(HTTPException) as error:
        credentials.authorize_data(request(shared), credentials.WEBHOOK)
    assert error.value.status_code == 503


@pytest.mark.parametrize("operation", [credentials.USER_PEER_READ, credentials.USER_PEER_WRITE])
@pytest.mark.parametrize("configured", [None, "", "   "])
def test_unavailable_peer_token_names_setting(operation, configured, tokens, monkeypatch):
    if configured is None:
        monkeypatch.delenv(operation)
    else:
        monkeypatch.setenv(operation, configured)
    with pytest.raises(HTTPException) as error:
        credentials.authorize_data(request(tokens[operation]), operation)
    assert error.value.status_code == 503
    assert error.value.detail == f"Service credential unavailable for {operation}"


def test_duplicate_peer_tokens_name_both_settings(tokens, monkeypatch):
    read, write = credentials.USER_PEER_READ, credentials.USER_PEER_WRITE
    monkeypatch.setenv(write, tokens[read])
    for operation, other in ((read, write), (write, read)):
        with pytest.raises(HTTPException) as error:
            credentials.authorize_data(request(tokens[read]), operation)
        assert error.value.status_code == 503
        assert error.value.detail == f"Service credentials must differ for {operation} and {other}"
