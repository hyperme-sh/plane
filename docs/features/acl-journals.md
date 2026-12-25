# Protected ACL journals

For [HM-041](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md),
Plane owns transactions and rollback checks for the ACL verifier. ACL owns
caller binding, verification of signatures, current identities, grants and
revocations, and authorization of every operation. The issuer and browser
never use these private API routes, bearer tokens or raw snapshots.

## Wire contract

Send JSON with POST over private HTTPS under
`/api/v1/hypermesh/internal/acl/`. Use a dedicated `PLANE_ACL_JOURNAL_TOKEN`
as the sole Bearer credential. Plane uses the same fixed, canonical tenant
and protected source settings as the [credential lookup](acl-credential-source.md).
Enable only with complete protected data and all writers using Plane.

Every request includes `tenant`, `source` and `evaluatedAt` (current integer
Unix second). Add the resource selector for each pair of operations.

| Operations | Selector | Raw document bound |
| --- | --- | --- |
| contacts/read, contacts/commit | principal, kind (descriptor or vault) | 8 KiB descriptor or 28 bytes to 1 MiB vault |
| statements/read, statements/commit | scope | 4 MiB |
| media/read, media/commit | object (media_ prefix) | 6 MiB |
| groups/read, groups/commit | predicate (same-group or named-circle), setId (set_ prefix) | 4 MiB |

Reads return the credential lookup response including every account, echo
the selector, and add `revision`, `document`, `nonce` and `checkpoint`.
Document and nonce use standard padded base64. The checkpoint is lowercase
hex. An absent document has revision zero and three nulls. Existing media and
statement records may have revision zero **with** a checkpoint. Statement
scopes must already exist. Statement and media nonces stay stable on updates.

Commits repeat the selector and original time and scope fields. Supply
`authorityDigest`, `expectedRevision` and `expectedCheckpoint` from the read.
Include `heads` for all permanent principals when the verifier reports
rotation sequences. Otherwise omit it or use an empty object. Supply
`document` as the complete verified replacement bytes in base64. Omit it to
confirm an unchanged read before releasing an authorization result. An
unchanged document does not increase its revision. A commit echoes the
selector, scope, time and version 1 with the committed `authorityDigest`,
`revision` and `checkpoint`. Never reuse a stale decision or automatically
retry an uncertain commit.

## Contact and forum semantics

Contact access requires a verified owner, including owner-only vault reads.
ACL signs and checks its existing fence. Plane preserves the independent
contact checkpoint and revision for each principal and kind.

Statements and delegations share one provisioned document per scope.
Submit the verified retained rows, including cancellations, using the
original canonical JSON encoding. ACL must validate forum delivery authority
before submitting a forum update. Plane commits the signed rows, immutable
forum update journal, identity observations and owner floors together.
Reads include `floors`, a map keyed by principal with `minSeq`, `headSeq`,
`headId` per entry. Supply this entire map as `expectedFloors` on commit.
Optional `floors` carries just the new or advanced entries. Neither the
minimum nor the head may decrease, and a given sequence has one head ID.

## Media and groups

POST `media/catalog` with only the three common request fields for a list
of active object IDs in `objects` and group selectors in `groups`. It returns
the scope, time, version 1, `authorityDigest` and `catalogDigest`. Candidates
still require ACL authorization before disclosure. Reads and commits return
`catalogDigest` and `allocation` (null or an object with canonical UUID `id`
and lowercase hex `digest`). Media responses also report `active`, which
tracks the capacity index until cleanup completes. ACL must check deletion
and current policy in the document before permitting any access.

Use identical authority and catalog digests across **all** reads used for a
decision, including consent, withdrawal and wrap queries that span resources.
Send `expectedCatalog` and `expectedAllocation` from the read on every
media or group commit. A changed group invalidates prior media decisions.
Include `allocation` with the verified grant digest when creating a media
object or binding an allocation to a group. Group creation can precede its
allocation. A consumed allocation cannot be reassigned. Keep encrypted
payloads and storage provider configuration outside the ACL journals.

## Failure behavior

Malformed requests return 422, wrong credentials or domain 403, stale or
inconsistent data, capacity conflicts and expired decisions 409, unavailable
persistence or configuration 503. On failure discard the decision. On
success check the echoed scope, clock and current ACL policy again. Responses
are private and uncached. Never log history, tokens or document bytes.
