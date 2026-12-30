"""Catalog-only capability check shared with the isolated PostgreSQL contract."""

MAINTENANCE = """
    SELECT EXISTS (
        SELECT 1 FROM pg_catalog.pg_proc
        WHERE oid = to_regprocedure('host_capacity.maintenance(uuid,uuid,uuid,text)')
          AND prokind = 'f'
          AND has_function_privilege(current_user, oid, 'EXECUTE')
    )
"""
