"""Offline validation for conversation message persistence."""
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from pydantic import ValidationError

from hypermesh_service import conversation_messages as messages

DOTTED = "a" * 64 + "." + "b" * 64
OTHER = "c" * 64 + "." + "d" * 64


def _person_author(**changes):
    base = dict(
        person=dict(principal=DOTTED),
        assurance="bound",
        origin=dict(kind="sea", network="s3r.ch"),
    )
    return base | changes


def _fallback_bot(bot_name="cursor-worker", owner=None, **changes):
    base = dict(
        bot_pair=dict(owner_principal=owner or OTHER, bot_name=bot_name),
        assurance="owner-fallback",
        origin=dict(kind="sea", network="s3r.ch"),
    )
    return base | changes


def test_dotted_sea_principal_is_accepted():
    tenant = uuid4()
    scope = dict(tenant=tenant, conversation_id="forum-one", text="hello", mentions=[])
    messages.Append(**scope, author=_person_author())
    messages.Append(
        tenant=tenant,
        conversation_id="forum-one",
        text="hello",
        author=_fallback_bot(),
        mentions=[dict(principal=OTHER)],
    )
    with pytest.raises(ValidationError):
        messages.Append(**scope, author=_person_author(person=dict(principal="c" * 64)))


def test_append_schema_requires_xor_author():
    tenant = uuid4()
    scope = dict(tenant=tenant, conversation_id="forum-one", text="hello", mentions=[])
    messages.Append(**scope, author=_person_author())
    messages.Append(**scope, author=_fallback_bot())
    with pytest.raises(ValidationError):
        messages.Append(**scope, author=dict(assurance="bound", origin=dict(kind="sea", network="n")))


def test_human_author_must_use_bound_assurance():
    tenant = uuid4()
    scope = dict(tenant=tenant, conversation_id="forum-one", text="hello", mentions=[])
    with pytest.raises(ValidationError):
        messages.Append(**scope, author=_person_author(assurance="owner-fallback"))
    messages.Append(**scope, author=_person_author())


def test_owner_fallback_requires_bot_pair():
    tenant = uuid4()
    scope = dict(tenant=tenant, conversation_id="forum-one", text="hello", mentions=[])
    with pytest.raises(ValidationError):
        messages.Append(**scope, author=_person_author(assurance="owner-fallback"))
    messages.Append(**scope, author=_fallback_bot())
    messages.Append(
        **scope,
        author=dict(
            bot_pair=dict(owner_principal=OTHER, bot_name="x"),
            assurance="bound",
            origin=dict(kind="oauth", issuer="https://issuer.example", subject="sub"),
        ),
        client_message_id="cm-1",
        idempotency_principal=DOTTED,
    )


def test_client_message_id_requires_caller_principal():
    tenant = uuid4()
    scope = dict(tenant=tenant, conversation_id="forum", text="hi", mentions=[], author=_person_author())
    with pytest.raises(ValidationError):
        messages.Append(**scope, client_message_id="only-id")
    messages.Append(**scope, client_message_id="id", idempotency_principal=DOTTED)


def test_mention_shape_is_exclusive():
    with pytest.raises(ValidationError):
        messages.Mention(principal=DOTTED, owner_principal=OTHER, bot_name="x")
    with pytest.raises(ValidationError):
        messages.Mention(owner_principal=OTHER)
    messages.Mention(principal=DOTTED)
    messages.Mention(owner_principal=OTHER, bot_name="worker")


def test_mentions_match_handles_multiple_mentions():
    stored = [
        {"principal": OTHER},
        {"principal": DOTTED},
    ]
    expected = messages.canonical_mentions(
        [messages.Mention(principal=OTHER), messages.Mention(principal=DOTTED)]
    )
    assert messages.mentions_match(stored, expected)
    assert messages.mentions_match(list(reversed(stored)), expected)


def test_payload_idempotency_includes_author():
    row = SimpleNamespace(
        body="hello",
        reply_to=None,
        mentions=[],
        author=_person_author(),
    )
    assert messages.payload_matches(
        row,
        text="hello",
        reply_to=None,
        mentions=[],
        author=messages.canonical_author(messages.Author(**_person_author())),
    )
    assert not messages.payload_matches(
        row,
        text="hello",
        reply_to=None,
        mentions=[],
        author=messages.canonical_author(messages.Author(**_fallback_bot())),
    )
    row.author = _fallback_bot(bot_name="first")
    assert not messages.payload_matches(
        row,
        text="hello",
        reply_to=None,
        mentions=[],
        author=messages.canonical_author(messages.Author(**_fallback_bot(bot_name="second"))),
    )


def test_cursor_round_trip_and_invalid():
    assert messages.decode_cursor(messages.encode_cursor(1)) == 1
    assert messages.decode_cursor(messages.encode_cursor(2**40)) == 2**40
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        messages.decode_cursor("not-a-cursor")
    assert exc.value.status_code == 422


def test_api_refuses_other_credentials_and_tenants(monkeypatch):
    app = FastAPI()
    app.include_router(messages.router)
    app.state.hm_persist = SimpleNamespace(engine=object())
    tenant = str(uuid4())
    monkeypatch.setenv("PLANE_CONVERSATION_MESSAGES_TENANT_ID", tenant)
    monkeypatch.delenv(messages.CONVERSATION_MESSAGES, raising=False)
    body = dict(tenant=tenant, conversation_id="forum")
    with TestClient(app) as client:
        url = "/hypermesh/internal/conversation-messages/read"
        assert client.post(url, json=body).status_code == 503
        monkeypatch.setenv(messages.CONVERSATION_MESSAGES, "conversation-only")
        assert client.post(url, json=body, headers={"Authorization": "Bearer other"}).status_code == 403
        client.headers["Authorization"] = "Bearer conversation-only"
        assert client.post(url, json=body | {"tenant": str(uuid4())}).status_code == 403


def test_read_rejects_page_too_large():
    with pytest.raises(ValidationError):
        messages.Read(tenant=uuid4(), conversation_id="x", limit=101)