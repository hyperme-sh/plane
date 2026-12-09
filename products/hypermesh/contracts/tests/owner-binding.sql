CREATE TABLE host_organization_bindings (
	tenant_id UUID NOT NULL,
	keycloak_sub VARCHAR(512) NOT NULL,
	organization_id UUID NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
	PRIMARY KEY (tenant_id, keycloak_sub),
	CONSTRAINT uq_host_org_binding_organization UNIQUE (organization_id)
)

;

ALTER TABLE "host_organization_bindings" ENABLE ROW LEVEL SECURITY; ALTER TABLE "host_organization_bindings" FORCE ROW LEVEL SECURITY; CREATE POLICY owner_tenant ON "host_organization_bindings" USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));
