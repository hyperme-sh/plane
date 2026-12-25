-- No browser secret, raw OIDC subject or bearer token is stored.
CREATE TABLE auth_sea_enrollment (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    account text NOT NULL CHECK (account ~ '^[0-9a-f]{64}$'),
    principal text CHECK (principal ~ '^[A-Za-z0-9_-]{64}[.][A-Za-z0-9_-]{64}$'),
    challenge text,
    expires_at timestamptz,
    CHECK ((challenge IS NULL) = (expires_at IS NULL)),
    PRIMARY KEY (tenant_id, account),
    UNIQUE (tenant_id, principal)
);
ALTER TABLE auth_sea_enrollment ENABLE ROW LEVEL SECURITY;
ALTER TABLE auth_sea_enrollment FORCE ROW LEVEL SECURITY;
CREATE POLICY auth_sea_tenant ON auth_sea_enrollment
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
