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

Only statements/read, statements/delegation-read, statements/commit and statements/initialize accept the optional decision deadline. Plane also caps it at the journal policyUntil inside the transaction.

With a decision deadline, Plane requires `evaluatedAt <= now < deadline <= evaluatedAt + 10`
in Unix seconds at entry and immediately before commit. Reads check again
before returning. A committed write stays successful if the deadline passes
after commit. Without `deadline`, the original exact-second checks apply.
Response fields are unchanged. See [Squad freshness](https://github.com/hyperme-sh/acl-service/issues/362).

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

The journal credential and fixed tenant and source apply to all five operations,
including catalog reads and commits that only confirm a decision. A credential
for source verification cannot read or confirm a media decision. When a
withdrawal changes the catalog between read and confirmation, discard the
entire decision and evaluate again with fresh snapshots before releasing a wrap.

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

## Initialize a new Squad scope

Only ACL calls POST `statements/initialize` under the private prefix above.
ACL must first verify the user's current credential, exclusive grant for the
scope and forum, both owner rotation signatures and the object signature.
The browser cannot call Plane. The operation uses the journal bearer,
`tenant`, `source`, `scope`, `evaluatedAt` and the current `authorityDigest`.
Also send these fields.

* `rotation` is the signed SociACL v1 owner-rotate record at sequence one.
  The previous key is the enrolled principal and the previous ID is 64 zeros.
* `ownership` is the signed object record with that owner and a forum ID
  embedding that principal. Its issue time falls between rotation and evaluation.
* `floor` has minSeq and headSeq equal to one and the rotation ID as headId.
* `policy` is the verified trust object and `policyUntil` is its exclusive expiry.

Plane constructs the canonical owner-chain document (maximum 64 KiB). It
creates revision zero, its independent checkpoint and both floor copies
atomically under the source lock. The response includes the common fields,
scope, forum, revision, checkpoint and floors. An identical request against
the unchanged initial state returns the same checkpoint. A different document,
advanced scope, expired policy, stale authority or concurrent write conflicts
with HTTP 409. Verify the current state before retrying. Malformed records
return 422. Subsequent changes use the existing fenced commit.

## Fresh vault publication

[Plane #77](https://github.com/hyperme-sh/plane/issues/77) and
[ACL #337](https://github.com/hyperme-sh/acl-service/issues/337) serve
[Spanopticon #245](https://github.com/hyperme-sh/spanopticon/issues/245).
Use only for fresh vaults. There is no lookup of old Storage records.

POST to `vault/read` or `vault/commit` under the private ACL prefix with
the journal bearer, tenant, source, evaluatedAt, authorityDigest, principal
(SEA owner), vaultId and objectId. Use null for the head objectId, otherwise
the SHA-256 of the ciphertext. IDs, digests and revisions use 64 lowercase
hex digits. Both responses echo the read selector and return version 1,
revision and digest, without accounts. Both values are null for absence.

ACL checks the signed operation and uploads immutable ciphertext to private
Storage before publication. A commit adds digest, expectedRevision and
expiresAt (exclusive Unix second within 60 seconds of evaluatedAt).
Plane checks the enrolled principal and authority digest under the same lock
as rotations and revocations. Head creation requires a null expectedRevision.
Replacement requires the current revision and always assigns a fresh opaque
revision. Object creation requires a null expectedRevision and matching
digest and objectId. Repeating it returns the same pointer. On conflict (409)
read again under fresh authority. Only published pointers authorize candidate
lookup. ACL verifies the selected ciphertext against the returned digest.
Rejected uploads can leave unreferenced data in Storage.

See [Squad decision deadlines](https://github.com/hyperme-sh/docs/blob/main/design/squad-agent-workers.md#squad-decision-deadlines) for the shared timing and commit rules.
