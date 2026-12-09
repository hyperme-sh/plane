# Host identity and smoke discovery

Physical hosts are enrolled inventory. Startup seeds classes and catalogs, never
devices or physical-host benchmark results. Migration 0039 remains a historical
revision without an inventory mutation.

Set HYPERMESH_SMOKE_HOST_NAME in each environment to the name reported by the
agent. The agent sends HYPERMESH_HOST_NAME, or its operating-system hostname.
Discovery requires one enrolled, unarchived match. Missing or ambiguous names fail
immediately. An enrolled host still has to pass ordinary lease eligibility checks.

The plane issues a device UUID and one-time enrollment token at registration.
The agent generates a local WireGuard key for that enrollment and submits only its
public key with its name. The device credential binds that key to the registration;
WireGuard authenticates the tunnel. A name is never authentication.

Only the host's organization or host support (`operator:support`, which the
operator console's Hosts plugin requires) can register a device, issue its enroll
token or retire it. Console access alone (`operator:console`) is not enough.
A tenant session acts for the host organization bound to its subject, rechecked
against active membership and bans on every call; another organization's session
gets 403. Purpose=service exchange tokens and the internal token act for the whole
tenant, and machine credentials are refused. Because only the owner can issue an
enroll token, a token's host organization is the owner's.

`POST /devices` may omit `host_org_id`; the device is then registered under the
caller's own host organization from its membership (host support uses its own
membership if it has one, otherwise it must name the organization).
`GET /host-org` returns that organization and whether the caller acts for the
whole tenant. The dashboard registers boxes this way and shows enroll-token and
retire buttons only on hosts the caller may change, because the tenant's host
list includes every organization's boxes.

Retirement archives the device, revokes its credential and tunnel, and fails active
leases. Every configured AIuditor authority first revokes the device's signing key,
management and contract credentials and disables its host connections. If no
authority can be reached, retirement returns 503 and changes nothing. If some
revoked and another could not, the host is retired here anyway and the 503 asks for
a retry, which revokes again at every authority. Enrolling a replacement under the
same host name for the same owner retires the old install this way automatically:
a browser registration by the same account (or the same host organization for an
enroll-token install), or an enroll token for the same host organization replacing
an enroll-token install. An enroll token never replaces a browser-registered
install. Other name conflicts are refused with 409. Its history and public key remain attached to the old UUID. The old UUID
cannot receive another enrollment token. Register the same box again for a fresh
UUID and token. On the host, set the new token, HYPERMESH_HOST_NAME and
HYPERMESH_REENROLL=1, then restart the agent. The matching host-agent release
stages a fresh key for each new token and retains it across network retries.
Normal restarts reuse the saved identity. Private keys never enter the database.

For existing agents, upgrade before re-adding a box. Legacy enrollments remain
accepted during rollout but cannot be selected by name until the upgraded agent reports one on its authenticated heartbeat.
Archived credentials cannot be restored by seed or enrollment-token rotation.

The enrollment harness accepts --host-name, --class-id and --target, or the
corresponding HYPERMESH_SMOKE_HOST_NAME, HYPERMESH_HOST_CLASS_ID and
HYPERMESH_HOST_TARGET settings. Historical benchmark imports now require an
explicit --device-id and reject results older than that identity.

CI rejects UUID literals in scripts, workflows and seed.py. Synthetic device
fixtures live in tests and are not shipped as marketplace inventory.

Hardware capability fingerprints are separate from enrollment identity.
The companion host CLI provides `hypermesh-deploy inspect`: it reports the
hardware family, CPU/GPU, measured available memory, recommended llama.cpp
backend and build prerequisites. Known Jetson/AGX, DGX and Apple Silicon
families receive matching recommendations; other machines follow their
detected processor and runtime capabilities. The class fingerprint excludes
host names, serials, UUIDs, keys and changing free-memory readings.

`hypermesh-deploy inspect --benchmark --model /path/model.gguf` runs an
installed llama-bench only after the local model fits the measured budget.
Unknown accelerator memory fails closed. This is a local preflight report,
not automatic class assignment, installation or marketplace certification.
Existing certification jobs still supply the performance evidence.

The automated enrollment harness always preflights the target before portal
login or registration. Currently its supported admission profile is
`agx-large`: Jetson AGX Orin with at least 60 GiB reported RAM (the 64GB
class after firmware reservation), plus the pinned software checks.
Other classes fail closed until they have an admission validator. The generic
`hypermesh-deploy inspect` report is advisory and cannot bypass that gate.

WireGuard keys are unique across tenants, including archived registrations.
The database enforces concurrent claims. A duplicate returns HTTP 409 without
consuming the enrollment token or installing a failed update in the replica cache.
