CREATE TABLE plane_marketplace_listings (
    tenant_id uuid NOT NULL,
    id uuid NOT NULL,
    seller_id uuid NOT NULL,
    operation_id uuid NOT NULL,
    listing jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, id),
    UNIQUE (tenant_id, seller_id, operation_id)
);
ALTER TABLE plane_marketplace_listings ENABLE ROW LEVEL SECURITY;
ALTER TABLE plane_marketplace_listings FORCE ROW LEVEL SECURITY;
CREATE POLICY marketplace_scope ON plane_marketplace_listings
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
