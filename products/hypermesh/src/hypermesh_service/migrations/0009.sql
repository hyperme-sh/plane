CREATE TABLE hypermesh_token_attempts (
 tenant_id uuid NOT NULL, lease_id uuid NOT NULL REFERENCES hypermesh_leases(id) ON DELETE CASCADE,
 attempt_id uuid NOT NULL, reservation jsonb NOT NULL, receipt jsonb,
 PRIMARY KEY (tenant_id, lease_id, attempt_id)
);
ALTER TABLE hypermesh_token_attempts ENABLE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_token_attempts FORCE ROW LEVEL SECURITY;
CREATE POLICY owner_tenant ON hypermesh_token_attempts
 USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''))
 WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));
CREATE UNIQUE INDEX hypermesh_token_execution_once ON hypermesh_token_attempts
 (tenant_id, lease_id, (receipt->>'execution_id')) WHERE receipt IS NOT NULL;
