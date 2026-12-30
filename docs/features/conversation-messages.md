# Squad conversation message persistence

Plane owns durable message rows for the
[v0 conversation API](https://github.com/hyperme-sh/docs/blob/cursor/conversation-api-contract-d55c/design/conversation-api-contract.md)
([hyperme-sh/docs#39](https://github.com/hyperme-sh/docs/issues/39)), part of the
[Squad roadmap](https://github.com/hyperme-sh/docs/issues/40). Migration 0082 is
additive. The conversation service is the only caller; it performs ACL on every
public request and forwards authenticated writes and reads here.

## Caller and scope

Only the conversation service may POST JSON over private HTTPS to
`/api/v1/hypermesh/internal/conversation-messages/`. Configure a dedicated
`PLANE_CONVERSATION_MESSAGES_TOKEN` bearer and `PLANE_CONVERSATION_MESSAGES_TENANT_ID`
with the active tenant UUID. Missing or wrong credentials fail closed. Plane does
not evaluate forum grants or caller sessions on these routes.

## Operations

Each POST includes the active tenant UUID. Message and author shapes match the
shared contract. Human authors use `person` with assurance **`bound`**. Harness
posts that act for the signed-in owner with a self-declared bot name use
`bot_pair` with assurance **`owner-fallback`** and the declared `bot_name`.
Bound bot agents use `bot_pair` with assurance **`bound`**. Every author carries
a `sea` or `oauth` origin.

| POST | Body | Response |
| --- | --- | --- |
| `register` | `conversation_id` | `conversation_id` (idempotent) |
| `append` | `conversation_id`, `author`, `text`, optional `reply_to`, `mentions`, paired `client_message_id` and `idempotency_principal` | `message`, `replay` (true when idempotent retry) |
| `read` | `conversation_id`, optional `after_cursor`, optional `limit` (default 50, max 100) | `messages` in stable cursor order, optional `next_cursor` |
| `list` | `conversation_ids` (1–100 ids) | `conversations` registered for those ids (including forums with zero messages) |

`register` records a Squad forum conversation before the first message.
`append` also registers the conversation when needed. `read` returns messages
strictly after `after_cursor` in conversation order. Omit `after_cursor` to
start at the oldest retained message.

## Idempotency

When `client_message_id` is present, `idempotency_principal` is required and
scopes the key per caller principal as the public contract defines. The same
tenant, conversation, principal and `client_message_id` returns the original row
when `text`, `reply_to`, the stored `author` (including `fallback_bot_name` via
`bot_pair.bot_name` on `owner-fallback` posts), and the sorted mention list
match. A reuse with a different payload returns 409 `idempotency_conflict`.
Different principals may reuse the same `client_message_id` without collision.

`read` rejects syntactically valid cursors that do not identify an existing
message position in the requested conversation with 422 `invalid_cursor`.

## Limits and failures

Malformed bodies return 422, including `invalid_cursor` for unknown cursors.
Wrong service or tenant returns 403. Database or credential failures return 503.
Plane does not implement message edit, delete, push, or cross-forum listing.

## Contract alignment

Product review on
[hyperme-sh/docs#42](https://github.com/hyperme-sh/docs/pull/42#issuecomment-8226211407)
sets v0 message storage in Plane, `owner-fallback` authorship on `bot_pair`, and
`bound` assurance for human authors. Other contract topics (native agent tokens,
MCP `evaluatedAt`, public REST fields) belong to hyperme-sh/conversation-service,
not these internal operations.