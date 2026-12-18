-- Storage uses the existing Plane tenant identity and serializes selection on it.
CREATE TABLE storage_settings (
    id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
    provider text NOT NULL CHECK (provider IN ('s3', 'azure_blob')),
    is_enabled boolean NOT NULL,
    region text NOT NULL DEFAULT '',
    aws_access_key text,
    aws_secret_key text,
    aws_bucket_name text,
    azure_connection_string text,
    azure_container_name text,
    updated_by_user_id varchar(64),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, provider),
    CHECK ((provider = 's3' AND azure_connection_string IS NULL AND azure_container_name IS NULL)
        OR (provider = 'azure_blob' AND aws_access_key IS NULL AND aws_secret_key IS NULL
            AND aws_bucket_name IS NULL))
);
CREATE UNIQUE INDEX storage_active_provider ON storage_settings(tenant_id) WHERE is_enabled;
ALTER TABLE storage_settings ENABLE ROW LEVEL SECURITY;
ALTER TABLE storage_settings FORCE ROW LEVEL SECURITY;
CREATE POLICY storage_settings_tenant ON storage_settings
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
