CREATE TABLE social_post_grants (
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    grant_id uuid NOT NULL,
    principal text NOT NULL,
    destination text NOT NULL CHECK (destination IN ('farcaster','atproto','nostr')),
    account_ref uuid NOT NULL,
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    PRIMARY KEY (tenant_id, grant_id)
);
CREATE INDEX social_post_grant_owner ON social_post_grants (tenant_id, principal, destination);
ALTER TABLE social_post_grants ENABLE ROW LEVEL SECURITY;
ALTER TABLE social_post_grants FORCE ROW LEVEL SECURITY;
CREATE POLICY social_grant_scope ON social_post_grants
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
