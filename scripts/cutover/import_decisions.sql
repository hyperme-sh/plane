LOCK TABLE auth_token_issuance, sociacl_checkpoint_requests IN SHARE ROW EXCLUSIVE MODE;

DO $import$
DECLARE
    current_scope uuid;
    prior_scope text := current_setting('app.current_tenant_id', true);
BEGIN
    IF (SELECT count(*) FROM pg_temp.decision_counts) <> 1
       OR NOT EXISTS (
           SELECT FROM pg_temp.decision_counts
           WHERE issuances = (SELECT count(*) FROM pg_temp.auth_decisions)
             AND checkpoints = (SELECT count(*) FROM pg_temp.acl_decisions)
       ) THEN
        RAISE EXCEPTION 'Incomplete decision snapshot';
    END IF;

    INSERT INTO sociacl_checkpoint_requests (request_hash, consumed_at)
    SELECT request_hash, consumed_at FROM pg_temp.acl_decisions
    ON CONFLICT DO NOTHING;

    IF EXISTS (
        SELECT request_hash, consumed_at FROM pg_temp.acl_decisions
        EXCEPT ALL
        SELECT request_hash, consumed_at FROM sociacl_checkpoint_requests
    ) THEN
        RAISE EXCEPTION 'Conflicting decision snapshot';
    END IF;

    FOR current_scope IN SELECT DISTINCT tenant_id FROM pg_temp.auth_decisions ORDER BY tenant_id LOOP
        PERFORM set_config('app.current_tenant_id', current_scope::text, true);
        INSERT INTO auth_token_issuance (id, tenant_id, token_sha256, created_at)
        SELECT id, tenant_id, token_sha256, created_at FROM pg_temp.auth_decisions WHERE tenant_id = current_scope
        ON CONFLICT DO NOTHING;

        IF EXISTS (
            SELECT id, tenant_id, token_sha256, created_at FROM pg_temp.auth_decisions WHERE tenant_id = current_scope
            EXCEPT ALL
            SELECT id, tenant_id, token_sha256, created_at FROM auth_token_issuance WHERE tenant_id = current_scope
        ) THEN
            RAISE EXCEPTION 'Conflicting decision snapshot';
        END IF;
    END LOOP;
    PERFORM set_config('app.current_tenant_id', coalesce(prior_scope, ''), true);
END
$import$;
