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
path. The destination import sets the tenant locally for each source partition,
including the nil tenant, then restores the previous scope. Forced row security
remains enabled. No service client needs migration privileges.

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

## Auth event history

Install 0057 first. Stop Auth writers, drain the legacy relay, then stop the relay
and freeze the source. Never omit pending events from the snapshot. The staging
table rejects pending rows so that no import can implicitly acknowledge them.
Use the same transaction and snapshot precautions as above. Execute
`stage_auth_events.sql`, copy the following rows, then run `import_auth_events.sql`
before committing. Both sets of scripts can share one transaction.

| Temporary table | Frozen source | Columns |
| --- | --- | --- |
| auth_sent | Auth service_outbox | id, tenant_id, envelope, created_at, delivered_at |
| auth_received | Auth event_inbox | event_id, tenant_id, envelope, received_at |
| auth_event_counts | independent totals including all outbox rows | sent, received |

Delivered events retain their original IDs and delivery times. Received event
IDs are scoped to the Auth consumer and cannot suppress Plane delivery.
