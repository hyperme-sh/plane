# Import historical Auth and ACL decisions

Plane migrations 0052 and 0054 must already be installed. This offline operation
is separate from service startup. It covers issuance digests and consumed
checkpoint requests only. Keep the legacy event backlog intact for separate
reconciliation. Do not switch traffic on the strength of this import alone.

Use trusted, frozen source snapshots with writers stopped. Export all rows,
including the nil tenant, with row security set to off so a filtered export fails.
Use the column order below, preserve timestamp offsets and precision, and obtain
independent counts from the same frozen sources. Protect snapshots like database
backups. Use only the Plane migration connection with an owner-controlled search
path and full row visibility. Do not grant these privileges to service clients.

In a single Plane migration transaction, execute `stage_decisions.sql`, populate
the tables below via the migration connection's COPY FROM STDIN interface,
then execute `import_decisions.sql` and commit only on success.

| Temporary table | Frozen source | Columns |
| --- | --- | --- |
| auth_decisions | auth_token_issuance | id, tenant_id, token_sha256, created_at |
| acl_decisions | acl_service.sociacl_checkpoint_requests | request_hash, consumed_at |
| decision_counts | one row of independent source totals | issuances, checkpoints |

The import locks both destinations against concurrent writes. Identical rows
are accepted on retry. A missing row, duplicate source key or conflicting
destination aborts the transaction. Unrelated destination rows remain intact.
