# Protected ACL credential lookups

This [HM-041](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md)
handoff gives the trusted ACL verifier a complete view of a single enrolled
source. Plane owns the source markers, signed records, head floors and
checkpoint from migration 0059. ACL owns credential policy, signature and
revocation verification, and the final principal and current key selection.
Only ACL receives history. The issuer and browser never receive this token or
call either internal operation.

## Binding

Plane checks the source and journal roles against the same [service credentials](../../products/hypermesh/README.md#private-data-credentials) as other data operations. Reuse or an unreadable configured Payment read token file returns 503 before database access.

Use private HTTPS with exactly one Authorization header carrying
`Bearer <PLANE_ACL_CREDENTIAL_TOKEN>`. Configure Plane with the matching
`PLANE_ACL_CREDENTIAL_TENANT_ID` and `PLANE_ACL_CREDENTIAL_SOURCE_ID` as
canonical nonzero UUIDs. This deployment authorizes one tenant and protected
source. Use a unique, high-entropy token dedicated to this verifier.
Leave it unset until the enrolled domain and checkpoint have been reconciled
and all history writers serialize changes on the source and freshness rows.
Never log or cache credentials, history or responses.

## Read and verify

Send a JSON POST to `/api/v1/hypermesh/internal/acl/credential-source/read`.
The input consists of `tenant` and `source` UUID strings and `evaluatedAt`,
the current integer Unix second. No selector or principal filter is accepted.

Squad credential read and observe may include the optional decision deadline. The issuer lookup continues to use the current second.

With a decision deadline, Plane requires `evaluatedAt <= now < deadline <= evaluatedAt + 10`
in Unix seconds at entry and immediately before commit. Reads check again
before returning. A committed write stays successful if the deadline passes
after commit. Without `deadline`, the original exact-second checks apply.
Response fields are unchanged. See [Squad freshness](https://github.com/hyperme-sh/acl-service/issues/362).

A successful response echoes all three fields with `version` equal to 1,
`authorityDigest` containing the lowercase hex ACL v1 checkpoint and
`accounts` containing every account in database principal order.
Each account contains its `principal`, `genesis`, `entries` in revision
order starting at 1, and nullable integer `headFloor`. Genesis and entries
use standard padded base64 to preserve each original signed byte string.
A missing floor means no prior observation. A revision counts all entries,
including link and revoke records. The floor counts verified rotations.

Plane checks both enrolled source markers and the whole authority checkpoint
in one repeatable snapshot. The domain must contain 1–64 accounts, at most
16,384 entries and at most 4 MiB total raw record data. A single record may
use at most 256 KiB and a principal at most 512 UTF-8 bytes. No truncation or
pagination is allowed. A missing revision or a frozen fork rejects the domain.

ACL must check the echoed scope and time, verify the complete history under
the same current trust policy and calculate every verified head. It must
refuse missing, ambiguous, revoked, stale or invalid mappings. Never infer
identity from the first record, a wallet address, or an issuer subject.

## Confirm before using the mapping

POST `/api/v1/hypermesh/internal/acl/credential-source/observe` with the
original three input fields, the read's `authorityDigest` and `heads`,
an object mapping every principal to its verified nonnegative rotation
sequence. Plane rechecks the checkpoint and membership under the source
locks, advances all floors monotonically and commits the checkpoint in the
same transaction. This also confirms unchanged floors. The response echoes
`tenant`, `source` and `evaluatedAt` with `version` equal to 1 and the
committed `authorityDigest`. ACL must still check the clock, policy and
cancellation guard after confirmation and before returning a mapping.

Both operations refuse malformed input with 422, invalid service or domain
authorization with 403, stale or inconsistent state and contention with
409, and unavailable configuration or persistence with 503. After any
failure or lost response, discard the result and start a fresh evaluation.

See [Squad decision deadlines](https://github.com/hyperme-sh/docs/blob/main/design/squad-agent-workers.md#squad-decision-deadlines) for the shared timing and commit rules.
