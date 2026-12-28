-- Install after the participant schema as its owner. Runtime callers cannot
-- select a different principal or read the underlying inventory.
BEGIN;
CREATE OR REPLACE FUNCTION host_capacity.my_devices()
RETURNS TABLE (tenant_id uuid, device_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $$
    SELECT p.tenant_id, p.device_id
    FROM host_capacity.participant AS p
    WHERE p.login_role = session_user
$$;
REVOKE ALL ON FUNCTION host_capacity.my_devices() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION host_capacity.my_devices() TO plane_capacity_test, plane_capacity_production;
COMMIT;
