# ACL ciphertext lanes

[HM-041](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md)
moves the existing first-contact and contact-lane stores to Plane migration
0071. The opaque lane ID is independent of accounts and tenants. Storage
of ciphertext proves neither identity nor consent.

Private HTTPS POSTs under `/api/v1/hypermesh/internal/acl/lanes` require
the dedicated `PLANE_ACL_LANES_TOKEN` bearer. Both operations accept
`channel` and a 64-character lowercase hexadecimal `lane_id` and echo them.

* `/append` takes canonical base64 `ciphertext` and returns its SHA-256
  hex digest as `id`. A duplicate in the same lane and channel returns the
  original ID without charging quota or extending expiry.
* `/read` returns `messages` with `id` and base64 `ciphertext`, sorted by
  creation time then digest. Expired rows disappear from reads after seven
  days and are removed on the next successful append in the channel.

| Channel | Bytes per message | New messages per lane per minute | Channel bytes |
| --- | --- | --- | --- |
| first-contact | 94–8192 | 10 | 32 MiB |
| contact-lanes | 32–65536 | 30 | 64 MiB |

Each channel has its own 4096-message limit. Each lane holds at most
128 messages and 1 MiB. A channel-wide transaction lock serializes cleanup,
deduplication, accounting and insertion. Capacity exhaustion returns 429
with a 60-second retry interval. ACL public routes and deployment are unchanged.
