# Benchmark and fleet management

All routes are under `/api/v1/hypermesh/fleet`. The `admin` routes require a current
interactive network admin. The `leaser` routes resolve the current host organization
from the browser session. A leaser's class filter only includes that organization's hosts.

Service credentials, internal tokens, and purpose=`service` exchange JWTs are refused on
every fleet route. Only a human owner, leaser, or network-admin browser session may apply
fleet actions.

- `POST /admin/models/preview` validates a model revision and lists affected hosts by class.
- `PUT /admin/models` saves an immutable revision. An existing model ID may acquire new
  revisions. Reusing a revision ID with different parameters returns 409.
- `GET /admin/models` lists recent revisions. The supported Host bundles are `thin-v1`
  and `pack-v1`. The initial benchmark runner supports configured Jetson AGX and NX
  classes with the NVIDIA container backend. Workload dispatch requires an
  explicit version or channel tag from an approved repository. Plane approves
  `ghcr.io/hyperme-sh/llama-runtime`, including its moving `:test` tag, so
  hosts can pull the public runtime without ACR credentials. Plane rejects
  digest references for workload dispatch. See [runtime channels](../../../docs/runtime-channels.md)
  for deployment-approved workload repositories.
- `POST /{role}/actions/preview` resolves a class or explicit group of device IDs and
  returns a digest of the authorized targets. `PUT /{role}/actions` applies the same
  selector and action with that digest and a client-generated request ID. A changed
  selection returns 409 and requires a new preview.
- Network admins can schedule a one-off benchmark or a repeating benchmark using
  `interval_seconds`. Each plan freezes its selected hosts and model revision. Benchmark
  work reserves the host through the normal `self_use` lease path, as a renter would.
  Hosts claim due work through their existing authenticated job poll. If hardware,
  ownership, policy, or capacity changes, Plane rechecks eligibility before dispatch.
- Human operators enqueue `sell_pause` / resume jobs for pause actions; the fleet API never
  writes `admin_selling_hold`, `leaser_selling_hold`, or an internal `sell_state`.
  Leasers can block a model or retire an owned host. Leaser blocks take precedence over an
  admin's benchmark plan. A benchmark never changes the existing host certification. An
  unsuccessful run can be retried with a new request ID.
- `GET /{role}/actions`, `GET /{role}/actions/{request_id}`, and
  `GET /{role}/actions/{request_id}/runs` expose scoped history. An admin can stop future
  work in a benchmark plan with `PUT /admin/actions/{request_id}/cancel`. Already-dispatched
  work keeps its lease reservation until the result or assignment deadline.
- `GET /api/v1/hypermesh/gateway/control` and `PUT /api/v1/hypermesh/gateway/control`
  hold shared pause and drain state in Postgres for every gateway replica in the tenant.
For verified Metal channel jobs, Plane records the channel approval mode
alongside the observed executable hash and collector commit. Catalog reads
keep those observations separate from explicit runtime pins. Older results
retain the pinned policy check.
