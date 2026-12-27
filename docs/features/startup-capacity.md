# TEST startup capacity inventory

The [startup consumer scenario](https://github.com/hyperme-sh/docs/blob/main/architecture/startup-consumers.md)
needs separate selected and foreign catalog targets. The
TEST inventory workflow runs
`python -m hypermesh_service.startup_capacity` in the TEST Plane container.
It supplies the TEST deployment tier for this process. Plane checks the
issuer and Compose database identity before opening a read-only connection.

The fleet request contains only the two scenario catalogs.

```json
{"catalogs":["llama-3.1-8b-q4","llama-3.1-8b-q4-nx"]}
```

Plane reports one `TEST capacity fleet CATALOG RESULT` line per model.
It checks every active marketplace Host by device identity until a candidate
qualifies. A candidate takes precedence over a pending tunnel, which takes
precedence over unavailable capacity. No name, owner binding or fleet size
is prescribed. The original fixed request remains readable during rollout.

Plane reads marketplace placement data and reservations in one read-only
snapshot. It evaluates a detached copy using native renter placement.
The latest heartbeat must report a TEST build. The environment and the
specific catalog pair must be certified. Plane uses its renter host chooser,
including scheduling holds and model fit.

A qualifying host with no ready, assigned tunnel yields `tunnel_pending`.
A tunnel may be established later as part of a lease. A `candidate` has
passed these snapshot checks. It can still require a model load, a channel
update or a shared-capacity reservation. This command never contacts a
release source, reserves capacity, allocates a lease, or pulls tickets.
Only the scheduled Gateway checks can verify actual catalog visibility
and foreign isolation.

## Diagnosing missing rows

The five fleet diagnostics cover the marketplace, startup renter, aggregate
Host enrollment and each catalog. An empty marketplace view says nothing
about enrollment elsewhere. A tenant mismatch never widens the query.
Fleet reports omit device identifiers, names and owner details.
