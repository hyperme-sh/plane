# User wallet bindings

[Plane #312](https://github.com/hyperme-sh/plane/issues/312) supports
[User #250](https://github.com/hyperme-sh/user-service/issues/250) under the
[Plane ownership contract](https://github.com/hyperme-sh/docs/blob/main/design/v0-plus-design-paper.md).
User supplies the verified identity subject and the address recovered by
Auth. A wallet belongs to a person across tenants.

The private User listener accepts POST requests under
`/api/v1/hypermesh/internal/user/`. Each operation requires its own bearer.

* `wallet-binding` uses `PLANE_USER_WALLET_READ_TOKEN`. Send `subject`.
  The reply echoes it with `binding` set to null or an object containing
  `keycloak_sub`, nullable `email`, checksummed `wallet_address` and `bound_at`.
* `wallet-binding/bind` uses `PLANE_USER_WALLET_WRITE_TOKEN`. Send `subject`,
  `wallet_address`, optional `email` and optional UUID `command_id`. A 200
  reply echoes subject and command ID with status `applied` and the binding
  or `rejected` and a detail for an invalid or already claimed address.

The command primary key selects the first request. Plane commits its outcome
alongside the binding in one transaction. Replay
returns that outcome even after a rebind. Changing the original payload
returns 409. Without an ID each call is a new attempt. A database failure
returns 503. Retry an uncertain command with its original ID and payload.

Migrations 0053 and 0078 supply the tables. The manually dispatched service
workflow checks concurrent replay and rejected claims against PostgreSQL.
This API does not switch existing User traffic or copy any existing data.
