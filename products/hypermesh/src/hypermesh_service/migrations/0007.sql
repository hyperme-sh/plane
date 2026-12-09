CREATE TABLE hypermesh_lab_host_designations (
    id uuid PRIMARY KEY,
    sequence bigint GENERATED ALWAYS AS IDENTITY UNIQUE NOT NULL,
    tenant_id uuid NOT NULL,
    device_id uuid NOT NULL REFERENCES hypermesh_devices(id),
    previous_lab boolean NOT NULL,
    lab boolean NOT NULL,
    actor_subject varchar(512) NOT NULL,
    reason varchar(120) NOT NULL,
    created_at timestamptz NOT NULL
);
CREATE INDEX ix_hm_lab_designation_device ON hypermesh_lab_host_designations(tenant_id, device_id, sequence);
ALTER TABLE hypermesh_lab_host_designations ENABLE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_lab_host_designations FORCE ROW LEVEL SECURITY;
CREATE POLICY owner_tenant ON hypermesh_lab_host_designations
    USING (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''))
    WITH CHECK (tenant_id::text = nullif(current_setting('app.current_tenant_id',true),''));
CREATE TRIGGER remember_tenant AFTER INSERT OR UPDATE OF tenant_id ON hypermesh_lab_host_designations
    FOR EACH ROW EXECUTE FUNCTION remember_service_tenant();
CREATE FUNCTION hm_lab_designation_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Lab designation receipts cannot change';
END $$;
CREATE TRIGGER lab_designation_immutable BEFORE UPDATE OR DELETE ON hypermesh_lab_host_designations
    FOR EACH ROW EXECUTE FUNCTION hm_lab_designation_immutable();
