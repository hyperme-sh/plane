-- An empty object_id is the mutable head, never a ciphertext address.
CREATE TABLE acl_vault_pointers (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    principal text NOT NULL,
    vault_id text NOT NULL CHECK (vault_id ~ '^[0-9a-f]{64}$'),
    object_id text NOT NULL,
    revision text NOT NULL CHECK (revision ~ '^[0-9a-f]{64}$'),
    digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),
    CHECK (object_id = '' OR object_id = digest),
    PRIMARY KEY (tenant_id, source_id, principal, vault_id, object_id),
    FOREIGN KEY (tenant_id, source_id, principal)
        REFERENCES acl_history_accounts(tenant_id, source_id, principal)
);
ALTER TABLE acl_vault_pointers ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_vault_pointers FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_vault_pointers
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);
