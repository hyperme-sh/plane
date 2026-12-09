-- Install software control in the owner schema without a foreign identity table.
-- Existing 0026 installations retain all rows and their migration fingerprint.
DO $software_control$
BEGIN
    IF to_regclass(quote_ident(current_schema()) || '.hypermesh_software_commands') IS NULL THEN
        CREATE TABLE hypermesh_software_commands (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            device_id uuid NOT NULL,
            action varchar(16) NOT NULL CHECK (action IN ('update','revert')),
            expected_sha256 varchar(64) NOT NULL CHECK (expected_sha256 ~ '^[a-f0-9]{64}$'),
            target_sha256 varchar(64) NOT NULL CHECK (target_sha256 ~ '^[a-f0-9]{64}$'),
            status varchar(16) NOT NULL CHECK (status IN ('pending','applied','failed')),
            running_sha256 varchar(64),
            reason varchar(64),
            created_at timestamptz NOT NULL,
            expires_at timestamptz NOT NULL,
            completed_at timestamptz
        );
        CREATE UNIQUE INDEX ix_hm_software_pending ON hypermesh_software_commands (tenant_id,device_id) WHERE status='pending';
        ALTER TABLE hypermesh_software_commands ENABLE ROW LEVEL SECURITY;
        ALTER TABLE hypermesh_software_commands FORCE ROW LEVEL SECURITY;
        CREATE POLICY tenant_isolation ON hypermesh_software_commands
        USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid)
        WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid);

        ALTER TABLE hypermesh_device_health ADD COLUMN build_version varchar(64),
            ADD COLUMN build_number bigint CHECK (build_number >= 0),
            ADD COLUMN build_channel varchar(16) CHECK (build_channel IN ('test','prod',''));
    ELSE
        ALTER TABLE hypermesh_software_commands
            DROP CONSTRAINT hypermesh_software_commands_tenant_id_fkey;
    END IF;
END;
$software_control$;
