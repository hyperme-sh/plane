-- Plane owns both the protected records and their independent freshness rows.

CREATE TABLE acl_sources (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    version integer NOT NULL CHECK (version = 1),
    FOREIGN KEY (tenant_id) REFERENCES tenants(id),
    CHECK (source_id <> '00000000-0000-0000-0000-000000000000'),
    PRIMARY KEY (tenant_id, source_id)
);
ALTER TABLE acl_sources ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_sources FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_sources
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_freshness_sources (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    version integer NOT NULL CHECK (version = 1),
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id)
);
ALTER TABLE acl_freshness_sources ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_freshness_sources FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_freshness_sources
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_authority_checkpoint (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    digest bytea NOT NULL,
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id)
);
ALTER TABLE acl_authority_checkpoint ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_authority_checkpoint FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_authority_checkpoint
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_history_accounts (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    principal text NOT NULL,
    genesis bytea NOT NULL,
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, principal)
);
ALTER TABLE acl_history_accounts ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_history_accounts FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_history_accounts
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_history_entries (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    principal text NOT NULL,
    revision bigint NOT NULL CHECK (revision > 0),
    entry bytea NOT NULL,
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, principal, revision),
    FOREIGN KEY (tenant_id, source_id, principal) REFERENCES acl_history_accounts(tenant_id, source_id, principal)
);
ALTER TABLE acl_history_entries ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_history_entries FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_history_entries
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_history_head_floors (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    principal text NOT NULL,
    head bigint NOT NULL CHECK (head >= 0),
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, principal),
    FOREIGN KEY (tenant_id, source_id, principal) REFERENCES acl_history_accounts(tenant_id, source_id, principal)
);
ALTER TABLE acl_history_head_floors ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_history_head_floors FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_history_head_floors
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_history_ciphertext (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    principal text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('recovery','wraps')),
    generation bigint NOT NULL CHECK (generation >= 1),
    payload bytea NOT NULL,
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, principal, kind),
    FOREIGN KEY (tenant_id, source_id, principal) REFERENCES acl_history_accounts(tenant_id, source_id, principal)
);
ALTER TABLE acl_history_ciphertext ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_history_ciphertext FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_history_ciphertext
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_ciphertext_heads (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    principal text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('recovery','wraps')),
    generation bigint NOT NULL CHECK (generation >= 0),
    digest bytea NOT NULL,
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, principal, kind)
);
ALTER TABLE acl_ciphertext_heads ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_ciphertext_heads FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_ciphertext_heads
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_contact_documents (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    principal text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('descriptor','vault')),
    revision bigint NOT NULL CHECK (revision > 0),
    nonce bytea NOT NULL,
    payload bytea NOT NULL,
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, principal, kind)
);
ALTER TABLE acl_contact_documents ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_contact_documents FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_contact_documents
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_contact_checkpoints (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    principal text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('descriptor','vault')),
    digest bytea NOT NULL,
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, principal, kind)
);
ALTER TABLE acl_contact_checkpoints ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_contact_checkpoints FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_contact_checkpoints
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_media_sources (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    object text NOT NULL,
    revision bigint NOT NULL CHECK (revision >= 0),
    nonce bytea NOT NULL,
    document bytea NOT NULL,
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, object)
);
ALTER TABLE acl_media_sources ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_media_sources FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_media_sources
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_media_checkpoints (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    object text NOT NULL,
    digest bytea NOT NULL,
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, object)
);
ALTER TABLE acl_media_checkpoints ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_media_checkpoints FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_media_checkpoints
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_statement_scopes (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    scope text NOT NULL,
    revision bigint NOT NULL CHECK (revision >= 0),
    nonce bytea NOT NULL,
    document bytea NOT NULL,
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, scope)
);
ALTER TABLE acl_statement_scopes ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_statement_scopes FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_statement_scopes
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_statement_checkpoints (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    scope text NOT NULL,
    digest bytea NOT NULL,
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, scope)
);
ALTER TABLE acl_statement_checkpoints ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_statement_checkpoints FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_statement_checkpoints
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_media_active (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    object text NOT NULL,
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, object),
    FOREIGN KEY (tenant_id, source_id, object) REFERENCES acl_media_checkpoints(tenant_id, source_id, object)
);
ALTER TABLE acl_media_active ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_media_active FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_media_active
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_group_media_sources (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    predicate text NOT NULL,
    set_id text NOT NULL,
    revision bigint NOT NULL CHECK (revision > 0),
    nonce bytea NOT NULL,
    document bytea NOT NULL,
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, predicate, set_id)
);
ALTER TABLE acl_group_media_sources ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_group_media_sources FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_group_media_sources
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_group_media_checkpoints (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    predicate text NOT NULL,
    set_id text NOT NULL,
    digest bytea NOT NULL,
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, predicate, set_id)
);
ALTER TABLE acl_group_media_checkpoints ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_group_media_checkpoints FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_group_media_checkpoints
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_media_allocations (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    allocation text NOT NULL,
    object text NOT NULL,
    digest bytea NOT NULL,
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, allocation),
    UNIQUE (tenant_id, source_id, object)
);
ALTER TABLE acl_media_allocations ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_media_allocations FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_media_allocations
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_group_allocations (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    allocation text NOT NULL,
    predicate text NOT NULL,
    set_id text NOT NULL,
    digest bytea NOT NULL,
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, allocation),
    UNIQUE (tenant_id, source_id, set_id)
);
ALTER TABLE acl_group_allocations ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_group_allocations FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_group_allocations
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_forum_owner_chain_floor_scopes (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    scope text NOT NULL,
    principal_limit bigint NOT NULL CHECK (principal_limit > 0),
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, scope),
    FOREIGN KEY (tenant_id, source_id, scope) REFERENCES acl_statement_scopes(tenant_id, source_id, scope)
);
ALTER TABLE acl_forum_owner_chain_floor_scopes ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_forum_owner_chain_floor_scopes FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_forum_owner_chain_floor_scopes
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_forum_owner_chain_floors (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    scope text NOT NULL,
    principal text NOT NULL,
    min_seq bigint NOT NULL CHECK (min_seq >= 0),
    head_seq bigint NOT NULL CHECK (head_seq BETWEEN min_seq AND 9007199254740991),
    head_id text NOT NULL CHECK (head_id ~ '^[0-9a-f]{64}$'),
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, scope, principal),
    FOREIGN KEY (tenant_id, source_id, scope) REFERENCES acl_forum_owner_chain_floor_scopes(tenant_id, source_id, scope)
);
ALTER TABLE acl_forum_owner_chain_floors ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_forum_owner_chain_floors FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_forum_owner_chain_floors
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_freshness_media_allocations (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    allocation text NOT NULL,
    object text NOT NULL,
    digest bytea NOT NULL,
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, allocation),
    UNIQUE (tenant_id, source_id, object)
);
ALTER TABLE acl_freshness_media_allocations ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_freshness_media_allocations FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_freshness_media_allocations
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_freshness_group_allocations (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    allocation text NOT NULL,
    predicate text NOT NULL,
    set_id text NOT NULL,
    digest bytea NOT NULL,
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, allocation),
    UNIQUE (tenant_id, source_id, set_id)
);
ALTER TABLE acl_freshness_group_allocations ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_freshness_group_allocations FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_freshness_group_allocations
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_freshness_forum_owner_chain_floor_scopes (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    scope text NOT NULL,
    principal_limit bigint NOT NULL CHECK (principal_limit > 0),
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, scope),
    FOREIGN KEY (tenant_id, source_id, scope) REFERENCES acl_statement_checkpoints(tenant_id, source_id, scope)
);
ALTER TABLE acl_freshness_forum_owner_chain_floor_scopes ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_freshness_forum_owner_chain_floor_scopes FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_freshness_forum_owner_chain_floor_scopes
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);

CREATE TABLE acl_freshness_forum_owner_chain_floors (
    tenant_id uuid NOT NULL,
    source_id uuid NOT NULL,
    scope text NOT NULL,
    principal text NOT NULL,
    min_seq bigint NOT NULL CHECK (min_seq >= 0),
    head_seq bigint NOT NULL CHECK (head_seq BETWEEN min_seq AND 9007199254740991),
    head_id text NOT NULL CHECK (head_id ~ '^[0-9a-f]{64}$'),
    FOREIGN KEY (tenant_id, source_id) REFERENCES acl_sources(tenant_id, source_id),
    PRIMARY KEY (tenant_id, source_id, scope, principal),
    FOREIGN KEY (tenant_id, source_id, scope) REFERENCES acl_freshness_forum_owner_chain_floor_scopes(tenant_id, source_id, scope)
);
ALTER TABLE acl_freshness_forum_owner_chain_floors ENABLE ROW LEVEL SECURITY;
ALTER TABLE acl_freshness_forum_owner_chain_floors FORCE ROW LEVEL SECURITY;
CREATE POLICY source_scope ON acl_freshness_forum_owner_chain_floors
    USING (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid)
    WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id',true),'')::uuid
       AND source_id = nullif(current_setting('app.acl_source_id',true),'')::uuid);
