LOCK TABLE service_outbox, consumer_event_inbox IN SHARE ROW EXCLUSIVE MODE;
DO $import$
DECLARE
    current_scope uuid;
    prior_scope text := current_setting('app.current_tenant_id', true);
BEGIN
    IF (SELECT count(*) FROM pg_temp.auth_event_counts) <> 1
       OR NOT EXISTS (
           SELECT FROM pg_temp.auth_event_counts
           WHERE sent = (SELECT count(*) FROM pg_temp.auth_sent)
             AND received = (SELECT count(*) FROM pg_temp.auth_received)
       ) THEN
        RAISE EXCEPTION 'Incomplete Auth event snapshot';
    END IF;

    FOR current_scope IN SELECT tenant_id FROM pg_temp.auth_sent UNION SELECT tenant_id FROM pg_temp.auth_received ORDER BY tenant_id LOOP
        PERFORM set_config('app.current_tenant_id', current_scope::text, true);
        INSERT INTO service_outbox (id, tenant_id, envelope, created_at, delivered_at)
        SELECT id, tenant_id, envelope, created_at, delivered_at FROM pg_temp.auth_sent WHERE tenant_id = current_scope
        ON CONFLICT DO NOTHING;
        INSERT INTO consumer_event_inbox (consumer, event_id, tenant_id, envelope, received_at)
        SELECT 'auth-service', event_id, tenant_id, envelope, received_at FROM pg_temp.auth_received WHERE tenant_id = current_scope
        ON CONFLICT DO NOTHING;

        IF EXISTS (
            SELECT id, tenant_id, envelope, created_at, delivered_at FROM pg_temp.auth_sent WHERE tenant_id = current_scope
            EXCEPT
            SELECT id, tenant_id, envelope, created_at, delivered_at FROM service_outbox WHERE tenant_id = current_scope
        ) OR EXISTS (
            SELECT event_id, tenant_id, envelope, received_at FROM pg_temp.auth_received WHERE tenant_id = current_scope
            EXCEPT
            SELECT event_id, tenant_id, envelope, received_at FROM consumer_event_inbox
            WHERE tenant_id = current_scope AND consumer = 'auth-service'
        ) THEN
            RAISE EXCEPTION 'Conflicting Auth event snapshot';
        END IF;
    END LOOP;
    PERFORM set_config('app.current_tenant_id', coalesce(prior_scope, ''), true);
END
$import$;
