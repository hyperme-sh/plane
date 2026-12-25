"""Validation contracts independent of PostgreSQL."""
from types import SimpleNamespace

from fastapi import HTTPException
import pytest
from pydantic import ValidationError

from hypermesh_service import acl_journals as acl
from hypermesh_service.acl_journal_store import decode, parse
from hypermesh_service.acl_media import Grant, group_binding


def test_statement_history_retains_cancellations_and_immutable_policy():
    body = SimpleNamespace(tenant="tenant")
    revocation = {"kind": "revocation", "record": {"delegationId": "cancelled"}}
    new = {"kind": "delegation", "record": {"id": "new"}}
    previous = {"forum": "forum", "rows": [], "policy": {}, "delegationRows": [revocation]}
    updated = previous | {"delegationRows": [revocation, new]}
    acl.validate_append(body, previous, updated)
    for change in ({"delegationRows": [new]}, {"delegationRows": [revocation, revocation, new]},
                   {"policy": {"issuer": "other"}}, {"rows": [new]}, {"forumUpdates": {"unknown": {}}}):
        with pytest.raises(HTTPException) as rejected:
            acl.validate_append(body, previous, updated | change)
        assert rejected.value.status_code == 409


def test_canonical_documents_and_size_bounds():
    assert decode("YWJj", 1, 3) == b"abc"
    for value in ("YWJj!", "AAAAAA==", "===="):
        with pytest.raises(HTTPException):
            decode(value, 1, 3)
    with pytest.raises(HTTPException):
        parse(b'{"scope":"one","scope":"another"}')


def test_wrong_resource_and_malformed_grants_refused():
    with pytest.raises(ValidationError):
        Grant(id="00000000-0000-0000-0000-000000000000", digest="a"*64)
    body = SimpleNamespace(tenant="tenant", source="source", predicate="same-group", setId="set_b", evaluatedAt=1)
    grant = {"id": "grant", "digest": "1"*64}
    doc = {"policyUntil": 10, "policy": {}, "allocation": {"allocation": "grant",
           "claims": dict(tenant="tenant", source="source", predicate="same-group", set="set_a")}}
    with pytest.raises(HTTPException):
        group_binding(body, doc, grant)
