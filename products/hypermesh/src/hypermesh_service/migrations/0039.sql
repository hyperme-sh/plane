CREATE TABLE hypermesh_accounting_grant_audit (
    tenant_id uuid NOT NULL,
    key_digest bytea NOT NULL CHECK (octet_length(key_digest) = 32),
    actor text NOT NULL CHECK (actor <> ''),
    scope_kind text NOT NULL CHECK (scope_kind IN ('user', 'organization')),
    scope_id uuid NOT NULL,
    amount bigint NOT NULL CHECK (amount >= 0),
    unit text NOT NULL CHECK (unit = 'milliseconds'),
    reason text NOT NULL CHECK (reason <> ''),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, key_digest)
);
ALTER TABLE hypermesh_accounting_grant_audit ENABLE ROW LEVEL SECURITY;
ALTER TABLE hypermesh_accounting_grant_audit FORCE ROW LEVEL SECURITY;
CREATE POLICY hypermesh_accounting_grant_audit_tenant ON hypermesh_accounting_grant_audit
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
