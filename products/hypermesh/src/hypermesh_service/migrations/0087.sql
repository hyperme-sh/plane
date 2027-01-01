-- Recorded only as part of a committed billing change. Keep the event payload private.
CREATE TABLE payment_usd_events (
    tenant_id uuid NOT NULL,
    event_id text NOT NULL,
    payload_sha256 text NOT NULL,
    billing_record_id uuid NOT NULL,
    PRIMARY KEY (tenant_id, event_id),
    FOREIGN KEY (tenant_id, billing_record_id) REFERENCES billing_records (tenant_id, id)
);
CREATE INDEX payment_usd_events_billing ON payment_usd_events (tenant_id, billing_record_id);
ALTER TABLE payment_usd_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE payment_usd_events FORCE ROW LEVEL SECURITY;
CREATE POLICY owner_tenant ON payment_usd_events
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid);
