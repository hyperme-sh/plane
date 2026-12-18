-- Consumers can independently process the same event.
CREATE TABLE consumer_event_inbox (
    consumer text NOT NULL CHECK (length(consumer) > 0),
    event_id uuid NOT NULL,
    tenant_id uuid NOT NULL,
    envelope jsonb NOT NULL,
    received_at timestamptz NOT NULL,
    PRIMARY KEY (consumer, event_id)
);
ALTER TABLE consumer_event_inbox ENABLE ROW LEVEL SECURITY;
ALTER TABLE consumer_event_inbox FORCE ROW LEVEL SECURITY;
CREATE POLICY consumer_inbox_tenant ON consumer_event_inbox
USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid);
