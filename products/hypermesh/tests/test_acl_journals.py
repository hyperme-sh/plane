"""Validation contracts independent of PostgreSQL."""
from hashlib import sha256
from types import SimpleNamespace

from fastapi import HTTPException
import pytest
from pydantic import ValidationError

from hypermesh_service import acl_journals as acl
from hypermesh_service.acl_journal_store import decode, encoded, parse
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


def test_nil_grant_refused():
    with pytest.raises(ValidationError):
        Grant(id="00000000-0000-0000-0000-000000000000", digest="a"*64)


@pytest.mark.parametrize("change", [
    {"tenant": "other"}, {"source": "other"}, {"predicate": "named-circle"},
    {"setId": "set_b"}, {"evaluatedAt": 10},
])
def test_group_grant_requires_matching_scope_and_fresh_policy(change):
    scope = dict(tenant="tenant", source="source", predicate="same-group", setId="set_a", evaluatedAt=1)
    bound = dict(allocation="grant", claims=dict(tenant="tenant", source="source",
                                               predicate="same-group", set="set_a"))
    grant = {"id": "grant", "digest": sha256(encoded(bound)).hexdigest()}
    doc = {"policyUntil": 10, "policy": {}, "allocation": bound}
    group_binding(SimpleNamespace(**scope), doc, grant)
    with pytest.raises(HTTPException) as rejected:
        group_binding(SimpleNamespace(**(scope | change)), doc, grant)
    assert rejected.value.status_code == 409


def test_initial_owner_chain_binds_owner_object_time_and_floor():
    owner = "A" * 64 + "." + "A" * 64
    rotation = acl.Rotation(v=1, kind="owner-rotate", principal=owner, seq=1, prevKey=owner,
                            nextKey="B" * 64 + "." + "B" * 64, prevId="0" * 64,
                            issuedAt=2, prevSig="p" * 128, nextSig="n" * 128)
    ownership = dict(object="forum_p_" + "0" * 192 + "_" + "a" * 32, owner=owner, issuedAt=3, sig="s"*128)
    body = dict(tenant="a"*36, source="b"*36, evaluatedAt=4, authorityDigest="c"*64, scope="scope",
                rotation=rotation.model_dump(), ownership=ownership, policy={}, policyUntil=5,
                floor=dict(minSeq=1, headSeq=1, headId=rotation.head_id()))
    document = parse(acl.StatementInit(**body).initial_document())
    assert document["rows"][0]["soul"] == body["floor"]["headId"]
    assert document["rows"][1]["soul"] == ownership["object"]
    for changes in ({"rotation": body["rotation"] | {"nextKey": owner}},
                    {"ownership": ownership | {"owner": rotation.nextKey}},
                    {"ownership": ownership | {"object": ownership["object"].replace("0", "1")}},
                    {"floor": body["floor"] | {"minSeq": 0}}, {"policyUntil": 4}, {"evaluatedAt": 2}):
        with pytest.raises(HTTPException):
            acl.StatementInit(**(body | changes)).initial_document()
    with pytest.raises(ValidationError):
        acl.StatementInit(**(body | {"rotation": body["rotation"] | {"seq": 2}}))


def test_delegation_read_only_selects_a_minted_partition():
    from hypermesh_service.acl_journal_store import squad_partition
    from hypermesh_service.credential_source import principal_source

    root = "00000000-0000-4000-8000-000000000001"
    scope = "squad_" + sha256(b"owner").hexdigest() + "_" + "a" * 32
    data = dict(tenant=root, source=root, evaluatedAt=100, scope=scope)
    assert squad_partition(acl.SquadJournalRead(**data)) == principal_source(root, "owner")
    for extra in ({"scope": "legacy"}, {"reader": "user"}, {"grantTarget": "peer"}, {"document": "write"}):
        with pytest.raises(ValidationError):
            acl.SquadJournalRead(**(data | extra))


@pytest.mark.parametrize("kind", ["read", "delegation-read", "commit", "initialize"])
@pytest.mark.parametrize("finish,returned,until", [(105, 106, 120), (105, 111, 120), (110, 111, 120), (105, 105, 105)])
def test_statement_decision_transaction(monkeypatch, kind, finish, returned, until):
    from unittest.mock import MagicMock
    from hypermesh_service import acl_journal_store as store, credential_source as source

    engine = MagicMock()
    tx = engine.begin.return_value
    tx.__enter__.return_value.execute.return_value.rowcount = 1
    digest = bytes(32)
    monkeypatch.setattr(source, "authorize", lambda *_: engine)
    monkeypatch.setattr(source, "locked_checkpoint", lambda *_: digest)
    monkeypatch.setattr(source, "snapshot", lambda *_: {})
    monkeypatch.setattr(source, "authority_digest", lambda *_: digest)
    monkeypatch.setattr(store, "squad_accounts", lambda *_: ({}, {}))
    clock = iter([102, finish, returned])
    monkeypatch.setattr(source, "time", lambda: next(clock))
    fields = dict(tenant="a"*36, source="00000000-0000-4000-8000-000000000001",
                  scope="squad_" + "a"*64 + "_" + "b"*32, evaluatedAt=100, deadline=110)
    write = kind in ("commit", "initialize")
    if kind == "initialize":
        # Exercise the real transaction boundary independently of signed row parsing.
        body = acl.StatementInit.model_construct(**fields, authorityDigest=digest.hex(), policyUntil=until)
    elif kind == "commit":
        body = acl.StatementCommit(**fields, authorityDigest=digest.hex(), expectedRevision=1,
                                   expectedCheckpoint=digest.hex(), expectedFloors={})
    elif kind == "delegation-read":
        body = store.SquadJournalRead(**fields)
    else:
        body = acl.Statement(**fields)

    def operate(db, stored):
        stored.limit_policy(until)
        return {}

    if finish >= min(110, until) or (not write and returned >= min(110, until)):
        with pytest.raises(HTTPException) as error:
            store.transaction(None, body, operate)
        assert error.value.status_code == 409
        if finish >= min(110, until):
            assert tx.__exit__.call_args.args[0] is HTTPException
    else:
        store.transaction(None, body, operate)
        tx.__exit__.assert_called_once_with(None, None, None)


def test_unrelated_journals_do_not_accept_deadlines():
    with pytest.raises(ValidationError, match="deadline"):
        acl.Contact(tenant="a"*36, source="b"*36, evaluatedAt=100, deadline=110, principal="p")
