CREATE TABLE gateway_router_documents (
    tenant_id uuid NOT NULL,
    gateway_id uuid NOT NULL,
    document_key varchar(72) NOT NULL,
    revision uuid NOT NULL,
    document jsonb NOT NULL CHECK (jsonb_typeof(document) = 'object'),
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_id, gateway_id, document_key)
);
CREATE INDEX gateway_router_document_expiry ON gateway_router_documents (tenant_id, expires_at);
ALTER TABLE gateway_router_documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE gateway_router_documents FORCE ROW LEVEL SECURITY;
CREATE POLICY owner_tenant ON gateway_router_documents
    USING (tenant_id::text = nullif(current_setting('app.current_tenant_id', true), ''))
    WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id', true), ''));
