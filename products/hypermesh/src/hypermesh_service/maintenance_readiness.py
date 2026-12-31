"""Catalog-only capability check shared with the isolated PostgreSQL contract."""

MAINTENANCE = """
    SELECT CASE
        WHEN p.oid IS NULL THEN 'missing'
        WHEN p.prokind <> 'f' OR p.prorettype <> 'text'::regtype OR p.proretset
          OR NOT p.prosecdef OR p.proowner <> n.nspowner THEN 'incompatible'
        WHEN NOT has_function_privilege(current_user, p.oid, 'EXECUTE') THEN 'denied'
        ELSE 'ready'
    END
    FROM pg_catalog.pg_namespace n
    LEFT JOIN pg_catalog.pg_proc p
      ON p.oid = to_regprocedure('host_capacity.maintenance(uuid,uuid,uuid,text)')
    WHERE n.nspname = 'host_capacity'
"""
