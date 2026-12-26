-- Events authenticates deliveries. Plane stores no signing secrets.
CREATE TABLE room_subscriptions (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    id uuid NOT NULL,
    room text NOT NULL CHECK (length(room) BETWEEN 1 AND 256),
    owner text NOT NULL,
    recipient text NOT NULL,
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, owner, room, recipient)
);
CREATE TABLE room_inbox (
    tenant_id uuid NOT NULL,
    subscription uuid NOT NULL,
    event_id text NOT NULL CHECK (length(event_id) BETWEEN 1 AND 256),
    position bigint GENERATED ALWAYS AS IDENTITY,
    received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    event jsonb NOT NULL CHECK (jsonb_typeof(event) = 'object'),
    PRIMARY KEY (tenant_id, subscription, event_id),
    FOREIGN KEY (tenant_id, subscription) REFERENCES room_subscriptions(tenant_id, id) ON DELETE CASCADE
);
CREATE INDEX room_inbox_page ON room_inbox (tenant_id, subscription, position);
CREATE INDEX room_inbox_expiry ON room_inbox (tenant_id, received_at);

ALTER TABLE room_subscriptions ENABLE ROW LEVEL SECURITY;
ALTER TABLE room_subscriptions FORCE ROW LEVEL SECURITY;
CREATE POLICY room_subscription_scope ON room_subscriptions
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
ALTER TABLE room_inbox ENABLE ROW LEVEL SECURITY;
ALTER TABLE room_inbox FORCE ROW LEVEL SECURITY;
CREATE POLICY room_inbox_scope ON room_inbox
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
