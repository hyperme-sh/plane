-- User writers must be stopped before the shared database is upgraded.
-- Clean Plane installations have no legacy authority table.
DO $migration$
DECLARE
    tenant uuid;
    previous_scope text := current_setting('app.current_tenant_id', true);
BEGIN
    IF to_regclass(current_schema() || '.organization_memberships') IS NULL THEN
        RETURN;
    END IF;
    LOCK TABLE organization_memberships IN SHARE MODE;
    LOCK TABLE identity_org_memberships IN SHARE ROW EXCLUSIVE MODE;

    FOR tenant IN SELECT id FROM tenants ORDER BY id LOOP
        PERFORM set_config('app.current_tenant_id', tenant::text, true);
        INSERT INTO identity_org_memberships
            (tenant_id, organization_id, user_id, role, can_purchase, active)
        SELECT tenant_id, organization_id, user_id, role, can_purchase_leases, enabled
        FROM organization_memberships WHERE tenant_id = tenant
        ON CONFLICT (organization_id, user_id) DO UPDATE
        SET role = excluded.role, can_purchase = excluded.can_purchase, active = excluded.active
        WHERE identity_org_memberships.tenant_id = excluded.tenant_id;

        UPDATE identity_org_memberships AS target
        SET active = false, can_purchase = false
        WHERE target.tenant_id = tenant AND NOT EXISTS (
            SELECT FROM organization_memberships AS source
            WHERE source.tenant_id = target.tenant_id
              AND source.organization_id = target.organization_id
              AND source.user_id = target.user_id
        );
    END LOOP;
    PERFORM set_config('app.current_tenant_id', coalesce(previous_scope, ''), true);
END
$migration$;
