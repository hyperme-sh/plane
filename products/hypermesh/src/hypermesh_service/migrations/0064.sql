CREATE TABLE authority_networks (
    id text PRIMARY KEY CHECK (length(id) BETWEEN 1 AND 255),
    enabled boolean NOT NULL DEFAULT true
);
CREATE TABLE authority_network_admins (
    network_id text NOT NULL REFERENCES authority_networks(id),
    user_id uuid NOT NULL REFERENCES users(id),
    enabled boolean NOT NULL DEFAULT true,
    PRIMARY KEY(network_id,user_id)
);
CREATE TABLE authority_tenants (
    tenant_id uuid PRIMARY KEY REFERENCES tenants(id),
    network_id text NOT NULL REFERENCES authority_networks(id)
);
ALTER TABLE authority_networks ENABLE ROW LEVEL SECURITY;
ALTER TABLE authority_networks FORCE ROW LEVEL SECURITY;
CREATE POLICY network_scope ON authority_networks USING (id=nullif(current_setting('app.current_network_id',true),'')) WITH CHECK (id=nullif(current_setting('app.current_network_id',true),''));
ALTER TABLE authority_network_admins ENABLE ROW LEVEL SECURITY;
ALTER TABLE authority_network_admins FORCE ROW LEVEL SECURITY;
CREATE POLICY network_scope ON authority_network_admins USING (network_id=nullif(current_setting('app.current_network_id',true),'')) WITH CHECK (network_id=nullif(current_setting('app.current_network_id',true),''));
ALTER TABLE authority_tenants ENABLE ROW LEVEL SECURITY;
ALTER TABLE authority_tenants FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_scope ON authority_tenants USING (tenant_id::text=nullif(current_setting('app.current_tenant_id',true),'')) WITH CHECK (tenant_id::text=nullif(current_setting('app.current_tenant_id',true),''));
CREATE FUNCTION require_platform_admin_identity() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS(SELECT 1 FROM users WHERE id=NEW.user_id AND tenant_id IS NULL) THEN
        RAISE EXCEPTION 'Network admin requires a platform identity' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER network_admin_identity BEFORE INSERT OR UPDATE ON authority_network_admins FOR EACH ROW EXECUTE FUNCTION require_platform_admin_identity();
