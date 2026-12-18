SET LOCAL row_security = off;
LOCK TABLE service_outbox, consumer_event_inbox IN SHARE ROW EXCLUSIVE MODE;
DO $import$
BEGIN
    IF (SELECT count(*) FROM pg_temp.auth_event_counts) <> 1
       OR NOT EXISTS (
           SELECT FROM pg_temp.auth_event_counts
           WHERE sent = (SELECT count(*) FROM pg_temp.auth_sent)
             AND received = (SELECT count(*) FROM pg_temp.auth_received)
       ) THEN
        RAISE EXCEPTION 'Incomplete Auth event snapshot';
    END IF;

    INSERT INTO service_outbox (id, tenant_id, envelope, created_at, delivered_at)
    SELECT id, tenant_id, envelope, created_at, delivered_at FROM pg_temp.auth_sent
    ON CONFLICT DO NOTHING;
    INSERT INTO consumer_event_inbox (consumer, event_id, tenant_id, envelope, received_at)
    SELECT 'auth-service', event_id, tenant_id, envelope, received_at FROM pg_temp.auth_received
    ON CONFLICT DO NOTHING;

    IF EXISTS (
        SELECT id, tenant_id, envelope, created_at, delivered_at FROM pg_temp.auth_sent
        EXCEPT
        SELECT id, tenant_id, envelope, created_at, delivered_at FROM service_outbox
    ) OR EXISTS (
        SELECT event_id, tenant_id, envelope, received_at FROM pg_temp.auth_received
        EXCEPT
        SELECT event_id, tenant_id, envelope, received_at FROM consumer_event_inbox
        WHERE consumer = 'auth-service'
    ) THEN
        RAISE EXCEPTION 'Conflicting Auth event snapshot';
    END IF;
END
$import$;
