# TEST startup capacity inventory

The [startup consumer scenario](https://github.com/hyperme-sh/docs/blob/main/architecture/startup-consumers.md)
needs separate selected and foreign catalog targets. The
[Infra CI check](https://github.com/FyberLabs/infra/pull/5379) runs
`python -m hypermesh_service.startup_capacity` in the TEST Plane container.
It supplies the TEST deployment tier for this process. Plane checks the
issuer and Compose database identity before opening a read-only connection.

The command accepts only the following request on standard input.

```json
{"hosts":["AGX64-1","J4012-1","MACMINI-1"],"catalogs":["llama-3.1-8b-q4","llama-3.1-8b-q4-nx"]}
```

It prints six lines in host then catalog order. Each has the form
`TEST capacity HOST CATALOG REASON`. A complete report exits successfully
even when no host qualifies. An invalid request or failed snapshot exits
with an error and no inventory.

Plane reads placement data and reservations for the marketplace tenant in
one repeatable-read transaction, then evaluates a detached copy. Host names
match case-insensitively among active records. Missing hosts or catalogs
yield `missing` and duplicate names yield `ambiguous`. Other reasons include
`not_enrolled`, `heartbeat_missing`, `stale`, `wrong_channel`, `paused`,
`class_mismatch`, `uncertified`, `occupied` and `ineligible`.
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
