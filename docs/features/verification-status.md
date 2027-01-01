# Verification status storage

[Verification persistence (D22)](https://github.com/hyperme-sh/docs/blob/main/design/v0-plus-design-paper.md#d22-verification-persistence)
places durable state in Plane. Migration 0090 stores a derived identity verdict
and the expiry of the security research grant in Unix seconds. Verification
owns the decision. No identity documents, raw subjects or provider responses
belong in this relation.

Plane calls `publish` in a tenant-scoped transaction with a complete snapshot
and monotonically increasing owner revision per tenant and member. A false
return means no write. An equal or older revision, changed subject digest or
retired binding cannot overwrite the row. Retirement clears both decisions
and prevents replay. Grant revocation publishes a null expiry.

Use `current` for decisions only. It hides expired grants and grants without
verified identity. Missing status confers no permission. The owner must check
account closure on every read and retire all affected bindings on erasure.
The digest must stay stable across reads and writes for the same binding.

This storage change exposes no HTTP endpoint. The service handoff under
[#284](https://github.com/hyperme-sh/plane/issues/284) still needs scoped
Verification service authentication, owner publication, and closure handling.
