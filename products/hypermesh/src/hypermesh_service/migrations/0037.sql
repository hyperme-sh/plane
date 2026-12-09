CREATE TABLE hypermesh_gateway_control (
    tenant_id uuid NOT NULL PRIMARY KEY,
    paused boolean NOT NULL DEFAULT false,
    draining boolean NOT NULL DEFAULT false,
    updated_at timestamptz NOT NULL
);

ALTER TABLE hypermesh_gateway_control ENABLE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_gateway_control FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON hypermesh_gateway_control
USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);