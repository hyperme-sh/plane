-- Tenant authority is external to the isolated Plane owner schema.
CREATE TABLE hypermesh_certification_shapes (
    tenant_id uuid NOT NULL,
    signature varchar(71) NOT NULL,
    name varchar(128) NOT NULL,
    hardware jsonb NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    approved_at timestamptz,
    approved_by varchar(512),
    PRIMARY KEY (tenant_id, signature)
);

ALTER TABLE hypermesh_certification_shapes ENABLE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_certification_shapes FORCE ROW LEVEL SECURITY;
CREATE POLICY certification_shape_tenant_scope ON hypermesh_certification_shapes
USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);

ALTER TABLE hypermesh_devices ADD COLUMN hardware_shape_signature varchar(71);
