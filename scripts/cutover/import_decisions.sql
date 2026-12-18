-- Run inside the transaction that populated the three temporary tables.
-- Fail closed if row security would hide any target or source records.
SET LOCAL row_security = off;
LOCK TABLE auth_token_issuance, sociacl_checkpoint_requests IN SHARE ROW EXCLUSIVE MODE;

DO $import$
BEGIN
    IF (SELECT count(*) FROM pg_temp.decision_counts) <> 1
       OR NOT EXISTS (
           SELECT FROM pg_temp.decision_counts
           WHERE issuances = (SELECT count(*) FROM pg_temp.auth_decisions)
             AND checkpoints = (SELECT count(*) FROM pg_temp.acl_decisions)
       ) THEN
        RAISE EXCEPTION 'Incomplete decision snapshot';
    END IF;

    INSERT INTO auth_token_issuance (id, tenant_id, token_sha256, created_at)
    SELECT id, tenant_id, token_sha256, created_at FROM pg_temp.auth_decisions
    ON CONFLICT DO NOTHING;
    INSERT INTO sociacl_checkpoint_requests (request_hash, consumed_at)
    SELECT request_hash, consumed_at FROM pg_temp.acl_decisions
    ON CONFLICT DO NOTHING;

    IF EXISTS (
        SELECT id, tenant_id, token_sha256, created_at FROM pg_temp.auth_decisions
        EXCEPT ALL
        SELECT id, tenant_id, token_sha256, created_at FROM auth_token_issuance
    ) OR EXISTS (
        SELECT request_hash, consumed_at FROM pg_temp.acl_decisions
        EXCEPT ALL
        SELECT request_hash, consumed_at FROM sociacl_checkpoint_requests
    ) THEN
        RAISE EXCEPTION 'Conflicting decision snapshot';
    END IF;
END
$import$;
