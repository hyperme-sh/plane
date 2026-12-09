CREATE TABLE squad_account_links (
    tenant_id uuid NOT NULL,
    link_id uuid NOT NULL,
    sea_pubkey text NOT NULL CHECK (sea_pubkey ~ '^[A-Za-z0-9_-]{43}\.[A-Za-z0-9_-]{43}$'),
    owner_id uuid NOT NULL,
    owner_sub text NOT NULL CHECK (char_length(owner_sub) BETWEEN 1 AND 256),
    linked_at timestamptz NOT NULL,
    revoked_at timestamptz,
    PRIMARY KEY (tenant_id, link_id)
);
CREATE UNIQUE INDEX squad_account_link_active_sea
    ON squad_account_links (tenant_id, sea_pubkey) WHERE revoked_at IS NULL;
CREATE UNIQUE INDEX squad_account_link_active_owner
    ON squad_account_links (tenant_id, owner_id) WHERE revoked_at IS NULL;
ALTER TABLE squad_account_links ENABLE ROW LEVEL SECURITY;
ALTER TABLE squad_account_links FORCE ROW LEVEL SECURITY;
CREATE POLICY squad_account_link_tenant ON squad_account_links
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);

CREATE TABLE squad_account_link_challenges (
    tenant_id uuid NOT NULL,
    jti uuid NOT NULL,
    expires_at timestamptz NOT NULL,
    consumed_at timestamptz,
    PRIMARY KEY (tenant_id, jti)
);
ALTER TABLE squad_account_link_challenges ENABLE ROW LEVEL SECURITY;
ALTER TABLE squad_account_link_challenges FORCE ROW LEVEL SECURITY;
CREATE POLICY squad_account_link_challenge_tenant ON squad_account_link_challenges
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);

CREATE TABLE squad_bot_bindings (
    tenant_id uuid NOT NULL,
    binding_id uuid NOT NULL,
    forum_id text NOT NULL CHECK (char_length(forum_id) BETWEEN 1 AND 256),
    bot_id uuid NOT NULL,
    agent_pubkey text NOT NULL CHECK (agent_pubkey ~ '^[A-Za-z0-9_-]{43}\.[A-Za-z0-9_-]{43}$'),
    owner_sea_pubkey text NOT NULL CHECK (owner_sea_pubkey ~ '^[A-Za-z0-9_-]{43}\.[A-Za-z0-9_-]{43}$'),
    issued_at timestamptz NOT NULL,
    revoked_at timestamptz,
    PRIMARY KEY (tenant_id, binding_id)
);
CREATE UNIQUE INDEX squad_bot_binding_active
    ON squad_bot_bindings (tenant_id, forum_id, bot_id) WHERE revoked_at IS NULL;
ALTER TABLE squad_bot_bindings ENABLE ROW LEVEL SECURITY;
ALTER TABLE squad_bot_bindings FORCE ROW LEVEL SECURITY;
CREATE POLICY squad_bot_binding_tenant ON squad_bot_bindings
    USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);