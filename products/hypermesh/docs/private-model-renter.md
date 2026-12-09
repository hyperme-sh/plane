# Private model renter placement

This extends the existing P1 hardware lease checkout. It is disabled unless
`HYPERMESH_MODEL_RENTER_ENABLED=1`; private upload, inspection, reviewed runtime
profiles, operator-trusted lab validation and AIuditor human admission are prerequisites.
This change performs no Azure deployment and enables no customer access.

The owner creates an ordinary unpaid P1 offer for their selected compatible host,
then calls `POST /api/v1/hypermesh/private-models/{revision_id}/placements` with
`validation_id` and `lease_id`. The service requires the same active renter owner,
clean sealed bytes, unchanged reviewed profile, positive measured lab soak/egress,
and a fresh matching AIuditor `allowed` verdict. The host must be an enrolled,
accepted, selling model host of the admitted class with fresh health and enough disk.
A deployment-controlled lab allowlist is required for validation; self-reported labs
cannot receive another owner's private weights.

Attach before normal checkout. The revision/runtime pin is immutable in PostgreSQL;
retries return the same binding and cannot retarget a paid lease. Generic lifecycle
persistence preserves the pin even when another replica has stale lease metadata.
The pin is omitted from ordinary lease response serialization and never contains SAS.

Payment creates a frozen private `lease_start` job using the existing billing and
lease lifecycle. Dispatch, device-bound read grants, successful result handling,
activation and ticket renewal recheck the authoritative private scope and current
owner permission. A revoked verdict, changed profile, nonclean revision, completed
job or changed host cannot obtain a new start grant. The host verifies the grant,
immutable blob identity, hash, size and runtime configuration before mounting.
Private results never stamp a public model catalog or class envelope.

The portal upload/validation/selection screens and operational revoke-stop/eviction,
manifest-aware deletion, storage budgets and scan reconciliation remain separate
roadmap work. Revocation blocks new grants and ticket renewals; this slice alone does
not stop an already running container immediately. Live transfer/startup acceptance
must be recorded before customer enablement. Models above 50 GB remain v1+.
