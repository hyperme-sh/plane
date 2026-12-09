-- Phone identities are not model hosts and have no hardware/selling fields.
CREATE TABLE hypermesh_client_machines (
    tenant_id uuid NOT NULL,
    device_id uuid NOT NULL,
    request_id uuid NOT NULL,
    public_key varchar(44) NOT NULL UNIQUE,
    wg_public_key varchar(44) NOT NULL UNIQUE,
    state jsonb NOT NULL CHECK (jsonb_typeof(state)='object' AND octet_length(state::text)<=16384),
    PRIMARY KEY (tenant_id,device_id),
    UNIQUE (tenant_id,request_id)
);
ALTER TABLE hypermesh_client_machines ENABLE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_client_machines FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON hypermesh_client_machines
USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid)
WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid);
