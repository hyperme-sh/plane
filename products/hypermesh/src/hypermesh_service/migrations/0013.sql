-- Additive bot registry; host identities and earlier schema versions unchanged.
CREATE TABLE visor_bots (
 tenant_id uuid NOT NULL,
 bot_id uuid NOT NULL,
 owner_id uuid NOT NULL,
 state jsonb NOT NULL,
 PRIMARY KEY (tenant_id, bot_id),
 CHECK (state->>'tenant_id' = tenant_id::text),
 CHECK (state->>'bot_id' = bot_id::text),
 CHECK (state->>'owner_id' = owner_id::text)
);
CREATE INDEX visor_bots_owner ON visor_bots (tenant_id, owner_id, bot_id);
ALTER TABLE visor_bots ENABLE ROW LEVEL SECURITY;
ALTER TABLE visor_bots FORCE ROW LEVEL SECURITY;
CREATE POLICY visor_bot_tenant ON visor_bots
 USING (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid)
 WITH CHECK (tenant_id = nullif(current_setting('app.current_tenant_id', true), '')::uuid);
