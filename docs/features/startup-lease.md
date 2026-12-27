# TEST startup lease history

During TEST deployment after owner binding, run
`python -m hypermesh_service.startup_lease ACTIVE_ID FOREIGN_ID` inside the
[Plane service](../../products/hypermesh/README.md) with its TEST tier,
issuer and Compose database. Supply the two catalog IDs from the Gateway
fixture declaration. Plane checks both exist in the marketplace and returns
organization_id, lease_id, catalog_id and foreign_catalog_id after commit.
Gateway remains responsible for proving key visibility and isolation.

Only the declared tenant, bound user and active organization membership
qualify. A repeat preserves the original ended lease. A conflict fails
deployment. This command never allocates a host, creates a ticket or calls
checkout. No HTTP endpoint or automatic service startup hook is installed.
The scheduled consumer must still verify lease visibility and foreign refusal.

The self-use trigger requires one reserved hour. Start and end timestamps
coincide, with zero loaded hours and zero tokens. See the
[cross-service contract](https://github.com/hyperme-sh/docs/blob/main/architecture/startup-consumers.md).
