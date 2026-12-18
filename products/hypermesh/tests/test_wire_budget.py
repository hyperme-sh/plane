from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.wire_budget import Charge, claim, reserve, verify


def test_accounting_boundary_and_missing_claim():
    db = MagicMock()
    values = {"reservation": uuid4()}
    db.scalar.return_value = values["reservation"]
    assert reserve(db, values, 86390) == 86400
    with pytest.raises(HTTPException):
        reserve(db, values, 86398)
    db.scalar.return_value = None
    with pytest.raises(HTTPException):
        reserve(db, values, 86410)
    with pytest.raises(HTTPException):
        verify(db, {"expires_at": 86500}, 86410)
    db.scalar.return_value = True
    assert verify(db, {"expires_at": 86500}, 86497) == 86500
    with pytest.raises(HTTPException):
        verify(db, {"expires_at": 86500}, 86498)


def test_no_grant_on_failed_commit(monkeypatch):
    token = str(uuid4())
    monkeypatch.setenv("PLANE_STORAGE_WIRE_TOKEN", token)
    request = MagicMock()
    body = Charge(tenant=uuid4(), generation=uuid4(), consumer=uuid4(),
                  purpose="turn", reservation=uuid4(), reserved_bytes=100)
    request.headers.getlist.return_value = []
    with pytest.raises(HTTPException) as exc:
        claim(body, request)
    assert exc.value.status_code == 403
    request.headers.getlist.return_value = [f"Bearer {token}"]
    transaction = request.app.state.hm_persist.engine.begin.return_value
    transaction.__enter__.return_value.scalar.side_effect = [body.tenant, 86410, body.reservation]
    transaction.__exit__.side_effect = SQLAlchemyError()
    with pytest.raises(HTTPException) as exc:
        claim(body, request)
    assert exc.value.status_code == 503
