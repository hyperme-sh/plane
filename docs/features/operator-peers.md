# Operator peers

[HM-041](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md)
moves peer metadata to Plane. Under `/api/v1/hypermesh/internal/user/operator/peers`,
POST `list` uses `PLANE_USER_PEER_READ_TOKEN` and POST `save` uses
`PLANE_USER_PEER_WRITE_TOKEN`. Each requires a signed operator session
and a current network grant. Pages contain up to 100 records ordered by
checked_at and id. Supply both fields as after when more is true.
User performs the health check. Plane commits the peer and audit together.
