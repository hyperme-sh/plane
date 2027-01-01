from unittest.mock import Mock

import jwt
import pytest
from fastapi import HTTPException, Request
from hypermesh_service import service_access


def test_service_only(monkeypatch):
    keys = Mock()
    keys.validate.side_effect = jwt.InvalidTokenError()
    monkeypatch.setattr(service_access, "issuer_keys", lambda: keys)
    bearer = (b"authorization", b"Bearer retired")
    for headers in ([], [(b"x-api-key", b"retired")], [bearer, bearer], [bearer]):
        with pytest.raises(HTTPException) as error:
            service_access.require_service(Request({"type": "http", "headers": headers}),
                                           "svc-example", "plane", "plane.example")
        assert error.value.status_code == 401
    keys.validate.assert_called_once_with("retired", client_id="svc-example", audience="plane",
                                          scopes=frozenset({"plane.example"}))
