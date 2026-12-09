# Canonical TEST Plane closure sources

The owner inventory is in
[closure_sources.json](../src/hypermesh_service/closure_sources.json). It covers
the current canonical TEST schema. Controlplane DB #76 consumes the
registered source set. Fresh TEST records carry the native links used for
discovery. The retired trusted-meter relations are outside this contract.

Use the tenant and native subject from the User-owned closure scope. Resolve
lease ownership through User's proven renter UUIDs, then match audit, ticket,
tunnel and job rows through the same tenant and lease. Callback claims follow
the same tenant and exact billing record through Payment. Orders and fills
carry organization and lease ownership. Active device and host ownership use
the same tenant and the native organization binding. A device label, catalog
name, site ID, or shared organization membership alone cannot identify a
disposable renter's rows.

Model revisions, validations, host registrations and owner markers carry
native subject references. Peer grants, site tokens, flags and delegated
state need their own exact native authority attribution. Accounting, events
and Squad payloads must be handled through their owning contracts when they
contain unresolved references. Fleet configuration and device observations
are not direct renter rows. Unresolved tenant, subject, lease or owner
lineage prevents a complete-zero result.

## Coordinator boundary

The existing owner inventory and close operation verify the User scope,
revoke access and record owner markers. They preserve running leases, standing
tunnels, device credentials and financial state. They supply no financial
epoch or coordinator installation proof.

DB #76 should pass exact scope and the expected financial epoch to the owner
operation. Register only after native row mutation and truncation fences
cover the source relations and tenant-linked attribution. Bind both old and
new actors on a transfer, and refuse ambiguous or incomplete coverage.
Expose bounded counts or owner references and grant the private worker
procedure execution only. TEST-only erasure requires the existing
database-bound policy and an exact row capability. Preserve shared host
state and current production behavior.

The separate `--install-test-closure-fences` owner migration entry point
expects an installed `plane_owner` schema and a database-bound TEST policy.
The installer takes the User-owned `account_lock_split_financial_registration()`
lock before attaching triggers, then calls
`account_register_split_financial_producer(text,integer,oid[])` in the same
transaction. Writes call
`account_guard_split_financial_write(text,oid,jsonb,jsonb)` with the producer,
native relation OID and old and new images. The truncation trigger always
rejects truncation of a registered source.

`discover_lease_closure_sources(text,timestamptz,uuid,bigint,integer)` uses
`account_lock_split_financial_scope(text,timestamptz,uuid,bigint)` to obtain
the verified tenant renter UUIDs. It walks tenant-matched leases and their
jobs, audits, tickets, token reservations, tunnels, violation operations,
fills and callbacks.
It reports bounded counts and whether there are more matches.

Direct subject discovery counts exact native actor references on registrations,
model records, access markers, and grants. It does not treat organization
membership as individual ownership. The callback erasure routine handles only
an expired claim for one unambiguous terminal tenant renter lease. It locks
the claim and asks User to authorize the exact row before deleting it through
the native write fence. It leaves the lease and its host resources in place.
In fenced TEST the normal handler releases a claim by expiring its exact
token, which permits reacquisition. Cleanup of expired rows requires the
coordinator's exact-row permission. Ordinary release outside fenced TEST
deletes only the claim bearing that token. Callback keys resolve through an
unambiguous billing ID, lease ID, or native accounting lease link written
when the claim is acquired.

Inherited discovery resolves typed event and meter references against the
tenant's lease, including the matching billing or reading when present.
Squad bot ownership uses account links that covered the binding's issuance
time. A missing or ambiguous historical link reports unresolved. The routine
returns counts and status within the private owner boundary.
Gateway counters inherit ownership through the exact tenant lease or tunnel.
When both links exist they must agree. Gateway-wide counters carry no renter link.
