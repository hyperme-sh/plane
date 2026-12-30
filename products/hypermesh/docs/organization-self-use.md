# Organization self-use

This owner transfer provides the API and durable lifecycle. Portal behavior
described below comes from the source product design and is not qualified by
this service-only change. A real contract owner remains required.

A verified host owner and the organization members that owner approves can
request a free one-hour lease on an enrolled host. This uses the renter API,
AIuditor contract, tunnel, start job, model/privacy policy and expiry paths.
Self-use creates no payment, test credit, refund obligation or host earnings.
It cannot interrupt an existing lease or model validation.

The current organization registry has one verified owner per organization.
The new self-use membership registry lets that owner authorize colleagues
without giving them permission to enroll, re-key, retire or administer hosts.
This is explicit owner-approved organization membership, not every person in
the marketplace tenant and not a claim supplied by a browser.

## Membership

With a tenant-session bearer, the verified owner can use these endpoints:

- `GET /api/v1/hypermesh/self-use-members` lists approved subjects.
- `PUT /api/v1/hypermesh/self-use-members/{member_subject}` grants membership.
- `DELETE /api/v1/hypermesh/self-use-members/{member_subject}` revokes it.

Use the colleague's verified identity subject UUID, not an email address or
another person's tenant user-row UUID. The member must already have an active,
subject-bound membership in this tenant. Enrollment/normal renter permissions
remain necessary to use the renter portal. An operator support role, service
key, internal token, organization ID in a body, or matching email grants no free
use. Owners cannot grant membership across tenants. Lookup failures refuse use.

Every creation and idempotent retry rechecks active tenant membership, bans,
owner binding and the current owner-approved membership for the selected host's actual
organization. A changed owner must reapprove grants. Revocation blocks subsequent requests. It does not interrupt an
already authorized, bounded lease; normal operator revocation handles an urgent
stop. This avoids preempting work as a side effect of membership administration.

## Request and use

In catalog or hardware checkout, select a host, then choose **Use my
organization's host for one hour, free**. The server verifies membership even
when that option is selected. API and CLI callers use the normal create door:

```json
{
  "request_id": "<stable request UUID>",
  "self_use": true,
  "kind": "p2_loaded_model",
  "catalog_id": "<published catalog ID>",
  "device_id": "<organization host UUID>",
  "purpose": "renter",
  "reserved_hours": 1,
  "contract_meters": ["wall_time", "capacity_block"]
}
```

P1 hardware requests use `kind: p1_hardware` and `class_id` instead of
`catalog_id`. Supported token/prompt digest meters may also be selected.
Normal usage counters and execution evidence continue to record consumption.
The v0 limit is elapsed reservation time, even when tokens are metered; this is
not an unlimited token entitlement. Renewal refuses self-use: request another
one-hour lease when the host is available. The portal retains a stable request
ID when retrying a failed submission. The background lease timer reloads
committed self-use reservations after a restart and retries tunnel/start setup
without a payment callback. Unstarted reservations expire after one hour or at
the owner contract expiry, whichever comes first.

Only eligible, enrolled, selling hosts can be selected. Self-use does not waive
certification, heartbeat freshness, protection requirements, catalog admission,
schedule holds or model loading checks. Host reservation and commitment check
run under the existing host lock before and after external contract work. An
existing offered, paid, starting, active or suspended lease blocks self-use.
No stop job is sent to displace another lease. Lab reservations remain protected.

The normal AIuditor owner must acknowledge a live contract before self-use is
committed. The existing `paid` state represents an authorized reservation on
this path; `self_use: true`, zero gross/atoms and a null billing ID distinguish
it from a settled marketplace payment. No fake contract or IR-purpose grant is
created. The normal ticket limit and one-hour reservation cap still apply.

## Receipts and accounting

Lease and receipt-provenance responses expose `self_use`, and the portal labels
these receipts as organization self-use with no charge or host earnings.
Classification is durable and cannot be converted into a paid lease. A database
trigger rejects billing bindings, nonzero money, test credit, non-renter purpose
and longer reservations on self-use rows. Settlement records lifecycle delivery
without provider calls or a payout entry.

Paid utilization, earnings and future marketplace reputation consumers must
exclude `self_use` rows; capacity availability still includes their reservations
because that host is occupied. The existing aggregate lease transition counter
continues to count all leases. Frozen v1 lifecycle events remain unchanged;
consumers requiring payment classification must resolve the lease record,
rather than infer paid activity from a start/end event alone.

Self-use is for internal organization use. Resale and proxying to third parties
are not permitted. Grants remain bound to the verified renter and normal model
access rules; the service cannot prove the ultimate recipient of arbitrary
requests outside its trust boundary. No automated off-platform resale detection
is claimed.

## Rollout and verification

Apply owner migration `hypermesh_0073_self_use` after the receipt migration and
before the API/UI. Existing rows default to paid-marketplace mode (`false`);
no historical lease is reclassified. Self-use memberships have tenant RLS.
The server, not a UI checkbox, enforces authorization and financial invariants.
This change does not alter live financial flags or deploy/start any lab lease.

Regression tests cover request limits, actual owner contracts, zero payment,
activation/close, retries, service-key refusal, occupied paid hosts, durable
owner grants/revocation, inactive users, cross-tenant and email impersonation,
and database mode/money/extension guards.

## Private hosting

The human owner reads `GET /api/v1/hypermesh/devices/{device_id}/private`
and sets `PUT /api/v1/hypermesh/devices/{device_id}/private/{true|false}`.
Both return a JSON object with a boolean `private` field. The default is false.
An enrolled host reporting `n/a` has made no privacy choice.

Private hosts are excluded from new marketplace allocations. A running
lease finishes under its existing contract. The owner and approved members
can still request a device-bound self-use lease with normal health,
certification, maintenance, pause and capacity checks. Disabling privacy
restores normal marketplace eligibility without clearing a hold.
