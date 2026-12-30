"""Private persistence for the Squad conversation API store."""
from __future__ import annotations

from contextlib import contextmanager
import base64
import binascii
import json
import os
from datetime import datetime, timezone
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from hypermesh_service.data_credentials import CONVERSATION_MESSAGES
from hypermesh_service.private_data import database, result

router = APIRouter(prefix="/hypermesh/internal/conversation-messages")
DEFAULT_LIMIT = 50
MAX_LIMIT = 100
CursorStr = Annotated[str, Field(min_length=1, max_length=24)]
ConversationId = Annotated[str, Field(pattern=r"^[!-~]{1,256}$")]
SeaPrincipal = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{64}[.][A-Za-z0-9_-]{64}$")]
CallerPrincipal = Annotated[str, Field(min_length=64, max_length=129, pattern=r"^[^\x00]+$")]
BotName = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[^\x00]+$")]


class Scope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant: UUID


class Person(BaseModel):
    model_config = ConfigDict(extra="forbid")
    principal: SeaPrincipal


class BotPair(BaseModel):
    model_config = ConfigDict(extra="forbid")
    owner_principal: SeaPrincipal
    bot_name: BotName


class OriginSea(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["sea"]
    network: str = Field(min_length=1, max_length=256, pattern=r"^[^\x00]+$")


class OriginOauth(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["oauth"]
    issuer: str = Field(min_length=1, max_length=2048, pattern=r"^[^\x00]+$")
    subject: str = Field(min_length=1, max_length=256, pattern=r"^[^\x00]+$")


class Author(BaseModel):
    model_config = ConfigDict(extra="forbid")
    person: Person | None = None
    bot_pair: BotPair | None = None
    assurance: Literal["bound", "owner-fallback"]
    origin: OriginSea | OriginOauth = Field(discriminator="kind")

    @model_validator(mode="after")
    def identity_matches_assurance(self) -> Author:
        if (self.person is None) == (self.bot_pair is None):
            raise ValueError("Author requires exactly one of person or bot_pair")
        if self.person is not None and self.assurance != "bound":
            raise ValueError("Human authors use assurance bound")
        if self.assurance == "owner-fallback" and self.bot_pair is None:
            raise ValueError("owner-fallback requires bot_pair with bot_name")
        return self


class Mention(BaseModel):
    model_config = ConfigDict(extra="forbid")
    principal: SeaPrincipal | None = None
    owner_principal: SeaPrincipal | None = None
    bot_name: BotName | None = None

    @model_validator(mode="after")
    def mention_target(self) -> Mention:
        has_principal = self.principal is not None
        has_bot = self.owner_principal is not None and self.bot_name is not None
        if has_principal == has_bot:
            raise ValueError("Mention requires principal or owner_principal with bot_name")
        if (self.owner_principal is None) != (self.bot_name is None):
            raise ValueError("owner_principal and bot_name must be set together")
        return self


class Register(Scope):
    conversation_id: ConversationId


class Append(Scope):
    conversation_id: ConversationId
    author: Author
    text: str = Field(min_length=1, max_length=65536, pattern=r"^[^\x00]+$")
    reply_to: UUID | None = None
    mentions: list[Mention] = Field(default_factory=list, max_length=64)
    client_message_id: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[^\x00]+$")] | None = None
    idempotency_principal: CallerPrincipal | None = None

    @model_validator(mode="after")
    def idempotency_scope(self) -> Append:
        if (self.client_message_id is None) != (self.idempotency_principal is None):
            raise ValueError("client_message_id and idempotency_principal are required together")
        return self


class Read(Scope):
    conversation_id: ConversationId
    after_cursor: CursorStr | None = None
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)


class List(Scope):
    conversation_ids: list[ConversationId] = Field(min_length=1, max_length=100)


def encode_cursor(position: int) -> str:
    return base64.urlsafe_b64encode(position.to_bytes(8, "big")).decode().rstrip("=")


def decode_cursor(value: str) -> int:
    try:
        padding = "=" * ((4 - len(value) % 4) % 4)
        raw = base64.urlsafe_b64decode(value + padding)
        if len(raw) != 8:
            raise ValueError("cursor width")
        position = int.from_bytes(raw, "big")
        if position < 1:
            raise ValueError("cursor range")
        return position
    except (ValueError, binascii.Error) as exc:
        raise HTTPException(422, "invalid_cursor") from exc


def mention_sort_key(row: dict) -> str:
    return json.dumps(row, sort_keys=True)


def canonical_mentions(mentions: list[Mention]) -> list[dict]:
    rows = [mention.model_dump(exclude_none=True) for mention in mentions]
    return sorted(rows, key=mention_sort_key)


def normalize_mentions(stored) -> list[dict]:
    if not isinstance(stored, list):
        return []
    rows = [
        {key: value for key, value in item.items() if value is not None}
        for item in stored
        if isinstance(item, dict)
    ]
    return sorted(rows, key=mention_sort_key)


def mentions_match(stored, expected: list[dict]) -> bool:
    return normalize_mentions(stored) == expected


def canonical_author(author: Author) -> dict:
    return author.model_dump(exclude_none=True)


def author_match(stored, expected: dict) -> bool:
    if not isinstance(stored, dict):
        return False
    try:
        stored_canon = canonical_author(Author.model_validate(stored))
    except Exception:
        return False
    return json.dumps(stored_canon, sort_keys=True) == json.dumps(expected, sort_keys=True)


def payload_matches(
    existing,
    *,
    text: str,
    reply_to: UUID | None,
    mentions: list[dict],
    author: dict,
) -> bool:
    stored_reply = existing.reply_to
    if stored_reply is not None and not isinstance(stored_reply, UUID):
        stored_reply = UUID(str(stored_reply))
    return (
        existing.body == text
        and stored_reply == reply_to
        and mentions_match(existing.mentions, mentions)
        and author_match(existing.author, author)
    )


def require_known_cursor(db, tenant: str, conversation_id: str, position: int) -> None:
    if position == 0:
        return
    if not db.scalar(
        text("""
            SELECT 1 FROM conversation_messages
            WHERE tenant_id=:tenant AND conversation_id=:conversation_id AND position=:position
        """),
        {"tenant": tenant, "conversation_id": conversation_id, "position": position},
    ):
        raise HTTPException(422, "invalid_cursor")


def author_message(existing) -> dict:
    created = existing.created_at
    if isinstance(created, datetime):
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        created_at = created.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    else:
        created_at = str(created)
    return dict(
        message_id=str(existing.message_id),
        conversation_id=existing.conversation_id,
        author=existing.author,
        reply_to=str(existing.reply_to) if existing.reply_to else None,
        mentions=existing.mentions,
        text=existing.body,
        created_at=created_at,
        cursor=encode_cursor(existing.position),
    )


def ensure_registered(db, tenant: str, conversation_id: str) -> None:
    db.execute(
        text("""
            INSERT INTO conversation_registry (tenant_id, conversation_id)
            VALUES (:tenant, :conversation_id)
            ON CONFLICT DO NOTHING
        """),
        {"tenant": tenant, "conversation_id": conversation_id},
    )


@contextmanager
def tenant_transaction(request, body: Scope):
    if not body.tenant.int or str(body.tenant) != os.getenv("PLANE_CONVERSATION_MESSAGES_TENANT_ID", ""):
        raise HTTPException(403, "Wrong conversation tenant")
    engine = database(request, CONVERSATION_MESSAGES)
    try:
        with engine.begin() as db:
            db.execute(text("SET LOCAL lock_timeout = '1s'"))
            db.execute(
                text("SELECT set_config('app.current_tenant_id', :id, true)"),
                {"id": str(body.tenant)},
            )
            if not db.scalar(
                text("SELECT id FROM tenants WHERE id=:tenant AND is_active FOR UPDATE"),
                {"tenant": str(body.tenant)},
            ):
                raise HTTPException(403, "Inactive tenant")
            yield db
    except SQLAlchemyError:
        raise HTTPException(503, "Conversation persistence unavailable") from None


def lookup_idempotent(db, params: dict):
    return db.execute(
        text("""
            SELECT message_id, conversation_id, position, author, reply_to, mentions, body, created_at
            FROM conversation_messages
            WHERE tenant_id=:tenant AND conversation_id=:conversation_id
              AND idempotency_principal=:idempotency_principal
              AND client_message_id=:client_message_id
        """),
        params,
    ).first()


@router.post("/register")
def register(request: Request, body: Register):
    with tenant_transaction(request, body) as db:
        ensure_registered(db, str(body.tenant), body.conversation_id)
        return result(conversation_id=body.conversation_id)


@router.post("/append")
def append(request: Request, body: Append):
    expected_mentions = canonical_mentions(body.mentions)
    expected_author = canonical_author(body.author)
    with tenant_transaction(request, body) as db:
        tenant = str(body.tenant)
        ensure_registered(db, tenant, body.conversation_id)
        params = {
            "tenant": tenant,
            "conversation_id": body.conversation_id,
            "client_message_id": body.client_message_id,
            "idempotency_principal": body.idempotency_principal,
        }
        if body.client_message_id:
            existing = lookup_idempotent(db, params)
            if existing:
                if not payload_matches(
                    existing,
                    text=body.text,
                    reply_to=body.reply_to,
                    mentions=expected_mentions,
                    author=expected_author,
                ):
                    raise HTTPException(409, "idempotency_conflict")
                return result(message=author_message(existing), replay=True)
        position = db.scalar(
            text("""
                SELECT COALESCE(MAX(position), 0) + 1 FROM conversation_messages
                WHERE tenant_id=:tenant AND conversation_id=:conversation_id
            """),
            params,
        )
        message_id = uuid4()
        insert = params | {
            "position": position,
            "message_id": str(message_id),
            "author": json.dumps(expected_author),
            "reply_to": str(body.reply_to) if body.reply_to else None,
            "mentions": json.dumps(expected_mentions),
            "body": body.text,
        }
        try:
            db.execute(
                text("""
                    INSERT INTO conversation_messages (
                        tenant_id, conversation_id, position, message_id, client_message_id,
                        idempotency_principal, author, reply_to, mentions, body
                    ) VALUES (
                        :tenant, :conversation_id, :position, :message_id, :client_message_id,
                        :idempotency_principal, CAST(:author AS jsonb), :reply_to, CAST(:mentions AS jsonb), :body
                    )
                """),
                insert,
            )
        except IntegrityError:
            if not body.client_message_id:
                raise HTTPException(503, "Conversation persistence unavailable") from None
            existing = lookup_idempotent(db, params)
            if not existing:
                raise HTTPException(503, "Conversation persistence unavailable") from None
            if not payload_matches(
                existing,
                text=body.text,
                reply_to=body.reply_to,
                mentions=expected_mentions,
                author=expected_author,
            ):
                raise HTTPException(409, "idempotency_conflict")
            return result(message=author_message(existing), replay=True)
        row = db.execute(
            text("""
                SELECT message_id, conversation_id, position, author, reply_to, mentions, body, created_at
                FROM conversation_messages
                WHERE tenant_id=:tenant AND conversation_id=:conversation_id AND position=:position
            """),
            insert,
        ).one()
        return result(message=author_message(row), replay=False)


@router.post("/read")
def read(request: Request, body: Read):
    if body.limit > MAX_LIMIT:
        raise HTTPException(422, "page_too_large")
    after = decode_cursor(body.after_cursor) if body.after_cursor else 0
    with tenant_transaction(request, body) as db:
        tenant = str(body.tenant)
        require_known_cursor(db, tenant, body.conversation_id, after)
        params = {
            "tenant": tenant,
            "conversation_id": body.conversation_id,
            "after": after,
            "limit": body.limit + 1,
        }
        rows = db.execute(
            text("""
                SELECT message_id, conversation_id, position, author, reply_to, mentions, body, created_at
                FROM conversation_messages
                WHERE tenant_id=:tenant AND conversation_id=:conversation_id AND position > :after
                ORDER BY position
                LIMIT :limit
            """),
            params,
        ).all()
        has_more = len(rows) > body.limit
        page = rows[: body.limit]
        messages = [author_message(row) for row in page]
        payload = dict(messages=messages)
        if has_more and page:
            payload["next_cursor"] = encode_cursor(page[-1].position)
        return result(**payload)


@router.post("/list")
def list_conversations(request: Request, body: List):
    with tenant_transaction(request, body) as db:
        rows = db.execute(
            text("""
                SELECT conversation_id FROM conversation_registry
                WHERE tenant_id=:tenant AND conversation_id = ANY(CAST(:ids AS varchar[]))
                ORDER BY conversation_id
            """),
            {"tenant": str(body.tenant), "ids": body.conversation_ids},
        )
        return result(conversations=[row.conversation_id for row in rows])