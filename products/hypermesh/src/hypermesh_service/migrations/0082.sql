-- Conversation service persists Squad forum messages; Plane holds no ACL state.
CREATE TABLE conversation_registry (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    conversation_id text NOT NULL CHECK (length(conversation_id) BETWEEN 1 AND 256),
    registered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, conversation_id)
);
CREATE TABLE conversation_messages (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    conversation_id text NOT NULL CHECK (length(conversation_id) BETWEEN 1 AND 256),
    position bigint NOT NULL CHECK (position > 0),
    message_id uuid NOT NULL,
    client_message_id text CHECK (client_message_id IS NULL OR length(client_message_id) BETWEEN 1 AND 128),
    idempotency_principal text CHECK (
        idempotency_principal IS NULL
        OR length(idempotency_principal) BETWEEN 64 AND 129
    ),
    author jsonb NOT NULL CHECK (jsonb_typeof(author) = 'object'),
    reply_to uuid,
    mentions jsonb NOT NULL CHECK (jsonb_typeof(mentions) = 'array'),
    body text NOT NULL CHECK (length(body) BETWEEN 1 AND 65536 AND position(E'\x00' in body) = 0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, conversation_id, position),
    UNIQUE (tenant_id, conversation_id, message_id),
    FOREIGN KEY (tenant_id, conversation_id)
        REFERENCES conversation_registry (tenant_id, conversation_id)
);
CREATE UNIQUE INDEX conversation_messages_idempotency
    ON conversation_messages (tenant_id, conversation_id, idempotency_principal, client_message_id)
    WHERE client_message_id IS NOT NULL AND idempotency_principal IS NOT NULL;
CREATE INDEX conversation_messages_page
    ON conversation_messages (tenant_id, conversation_id, position);

ALTER TABLE conversation_registry ENABLE ROW LEVEL SECURITY;
ALTER TABLE conversation_registry FORCE ROW LEVEL SECURITY;
CREATE POLICY conversation_registry_scope ON conversation_registry
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
ALTER TABLE conversation_messages ENABLE ROW LEVEL SECURITY;
ALTER TABLE conversation_messages FORCE ROW LEVEL SECURITY;
CREATE POLICY conversation_message_scope ON conversation_messages
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);