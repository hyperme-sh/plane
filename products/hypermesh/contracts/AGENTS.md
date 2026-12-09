# Host binding contract context

Hypermesh owns this package and host_organization_bindings. Keep Hypermesh,
auth-service and platform ORM implementations out of this package. Preserve
the original tenant/subject lock key, explicit scope predicates, caller GUCs,
RLS authority and whole-enrollment commit/rollback. Do not grant roles, accept
client-selected identity evidence or change schema. Public module:
host_binding_store. Test PostgreSQL lock compatibility, tenant identity scope,
rollback/RLS, owning auth/Hypermesh suites and isolated installed-wheel imports.

Only Hypermesh may import this persistence contract. Auth uses the protected
HTTP owner endpoint, never this package. Contract-only changes select shared CI
including auth consumer and Hypermesh owner tests. Binding tests live in the
Hypermesh package. A reservation alone grants no authority; membership grants
remain in auth's separate atomic transaction.
