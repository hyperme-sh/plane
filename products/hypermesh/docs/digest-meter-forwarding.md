# Named meter forwarding

The lease usage route accepts a count-only JSON body.

```json
{"meter":"token_digest_count","quantity":1000,"batch_id":"gateway-batch-1"}
```

Named readings require the assigned Gateway credential or the trusted internal
credential. Renter credentials retain legacy counter access only. Assignment is
checked again in the storage transaction. Quantities are strict
nonnegative integers. A repeated lease/meter/batch returns the existing reading;
changed quantity conflicts. Named leases reject legacy counter writes, and a
request cannot mix both formats. The new route accepts the two digest meters;
the storage vocabulary still includes wall time and capacity blocks.

For a hosted USD P2 offer, Plane freezes the catalog token price and requested
contract meters in the creation intent. Contract confirmation preserves that
snapshot. Internal enterprise accounting and wallet payments keep their existing
paths. A usage request cannot select price, contract or recipient terms.

The reading, pending Payment command and `plane.lease.usage.recorded.v1`
notification commit in one owner transaction. The sender first registers the
immutable terms, then forwards the usage with the reading ID as its idempotency
key. It checks the entire acknowledgement before marking a command sent. Lost
responses retry unchanged data; failures retain pending work. Notifications use
the existing owner event relay and do not decide money.

Once close or failure stops new readings, settlement waits until every pending
command for that lease is acknowledged. Payment computes its local prepaid
allocation. Plane does not substitute its counter total or publish a time-based
host payout for the named lease. Payment derives the host obligation
from the committed allocation. Gateway produces counts and flushes its batches
before a requested close. A late new batch is refused; an exact
stored batch may still replay after close.

## Configuration

This path is default-off. Keep it disabled until Payment supports host obligations and Gateway
supports the count producer contract. Source merges do not activate it.

- `HYPERMESH_DIGEST_METERS_ENABLED=true` selects the new path explicitly.
- `HYPERMESH_METER_PAYMENT_URL` is the Payment API prefix, including `/api/v1`.
- `HYPERMESH_METER_PAYMENT_TOKEN_FILE` supplies the service credential. The
  alternative `HYPERMESH_METER_PAYMENT_TOKEN` is intended for isolated checks.
- Payment grants must explicitly allow `bind_meter_terms`, `record_usage` and
  `settle` for the exact configured tenant/subject scopes. No wildcard grant is
  created by Plane.

The generic accounting capability list intentionally omits the conditional
settlement operation. Only a caller with immutable digest terms invokes it.
New owner migration 0018 is additive and shipped in both runtime image paths.
No package version, payment provider, production release or rollout setting is
changed by this source work.

## Gateway producer contract

The existing Gateway ticket pull now includes `digest_meters` only for confirmed
metered leases. Absence means the existing path; renters cannot select billing
through their chat payload. Before claiming a close, Plane asks the assigned
Gateway to fence new count requests and drain its durable batches. A missing
Gateway or incomplete count returns 503 without claiming the close.

Deployment configuration supplies `HYPERMESH_METER_GATEWAYS_JSON`, keyed by the
assigned Gateway UUID, with `url` (HTTPS origin) and `token_file` for its service
credential. No credential or destination comes from a renter or host request.
The response must match tenant, lease and Gateway. Keep digest rollout disabled
until Gateway can drain its batches and Payment can derive the host obligation. Abrupt host failure or unknown
usage can leave settlement pending; no missing count is converted to zero.

The activated lease retains its original digest Gateway UUID in owner data.
Ticket expiry and host stop can detach the tunnel and release host capacity;
count delivery and draining still use the original binding. Digest reassignment
is refused until a separately supported handoff can account for pending work.

Gateway must register each request's batch ID and selected meter set before
starting host work. Admission checks the current signed ticket and allocated
assignment under owner transaction locks. First quantities also require a current
signed ticket and allocated assignment. After expiry/detachment only exact
stored quantities replay; an admitted ID alone cannot authorize a new quantity.
Uncommitted counts remain pending for verified recovery in Gateway #69.
Final settlement still requires all Gateway-local pending work to drain.
