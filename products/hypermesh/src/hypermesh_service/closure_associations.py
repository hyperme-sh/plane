"""Native host, reviewer, and runtime association cleanup for canonical TEST."""

ACTOR_TABLES = (
    "host_organization_bindings",
    "hypermesh_host_registrations",
    "hypermesh_onboarding_runs",
    "hypermesh_devices",
)

DDL = """
CREATE OR REPLACE FUNCTION plane_owner.require_open_association_actor()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    actor text;
    previous_actor text;
BEGIN
    CASE TG_TABLE_NAME
        WHEN 'host_organization_bindings' THEN actor := NEW.keycloak_sub;
        WHEN 'hypermesh_host_registrations' THEN actor := NEW.owner_sub;
        WHEN 'hypermesh_onboarding_runs' THEN actor := NEW.approved_by;
        WHEN 'hypermesh_devices' THEN
            actor := NEW.path_a->>'reviewed_by';
            IF actor IS NOT NULL AND jsonb_typeof(NEW.path_a->'reviewed_by') <> 'string' THEN
                RAISE EXCEPTION 'A native reviewer identity is required' USING ERRCODE = '42501';
            END IF;
        ELSE RAISE EXCEPTION 'Unknown Plane association table' USING ERRCODE = '42501';
    END CASE;
    IF TG_OP = 'UPDATE' THEN
        CASE TG_TABLE_NAME
            WHEN 'host_organization_bindings' THEN previous_actor := OLD.keycloak_sub;
            WHEN 'hypermesh_host_registrations' THEN previous_actor := OLD.owner_sub;
            WHEN 'hypermesh_onboarding_runs' THEN previous_actor := OLD.approved_by;
            WHEN 'hypermesh_devices' THEN previous_actor := OLD.path_a->>'reviewed_by';
        END CASE;
    END IF;
    IF actor IS NOT NULL AND actor IS DISTINCT FROM previous_actor THEN
        PERFORM user_owner.account_require_split_open_actor(actor);
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION plane_owner.erase_test_personal_associations(
    p_subject text, p_closed_at timestamptz, p_tenant uuid, p_epoch bigint, p_limit integer
) RETURNS TABLE(processed integer, remaining boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    actors text[];
    renters uuid[];
    prior_tenant text := current_setting('app.current_tenant_id', true);
    changed integer;
    total integer := 0;
BEGIN
    PERFORM test_authority.require_test_database();
    IF p_tenant IS NULL OR p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 100 THEN
        RAISE EXCEPTION 'Bounded tenant association cleanup required' USING ERRCODE = '42501';
    END IF;
    SELECT scope.actors, scope.renter_ids INTO STRICT actors, renters
    FROM user_owner.account_lock_split_personal_scope(p_subject, p_closed_at, p_tenant, p_epoch) AS scope;
    IF (SELECT count(*) FROM pg_trigger t
        WHERE t.tgrelid = ANY(ARRAY['plane_owner.host_organization_bindings'::regclass,
            'plane_owner.hypermesh_host_registrations'::regclass, 'plane_owner.hypermesh_onboarding_runs'::regclass,
            'plane_owner.hypermesh_devices'::regclass]::oid[])
          AND t.tgname = 'closure_association_actor' AND t.tgenabled = 'A'
          AND t.tgtype = 23 AND t.tgqual IS NULL AND NOT t.tgisinternal
          AND t.tgfoid = 'plane_owner.require_open_association_actor()'::regprocedure) <> 4 THEN
        RAISE EXCEPTION 'Plane association actor fences required' USING ERRCODE = '42501';
    END IF;
    PERFORM set_config('app.current_tenant_id', p_tenant::text, true);

    -- Select each bounded set once before changing any of its rows.
    WITH batch AS MATERIALIZED (
        SELECT candidate.keycloak_sub FROM plane_owner.host_organization_bindings candidate
        WHERE candidate.tenant_id = p_tenant AND candidate.keycloak_sub = ANY(actors)
        ORDER BY candidate.keycloak_sub LIMIT p_limit FOR UPDATE NOWAIT
    )
    DELETE FROM plane_owner.host_organization_bindings b
    WHERE b.tenant_id = p_tenant AND b.keycloak_sub IN (SELECT keycloak_sub FROM batch);
    GET DIAGNOSTICS changed = ROW_COUNT;
    total := total + changed;

    WITH batch AS MATERIALIZED (
        SELECT candidate.id FROM plane_owner.hypermesh_host_registrations candidate
        WHERE candidate.tenant_id = p_tenant AND candidate.owner_sub = ANY(actors)
          AND (candidate.state IN ('denied', 'completed') OR (
              candidate.state IN ('pending', 'approved') AND candidate.expires_at <= transaction_timestamp()
          )) AND jsonb_typeof(candidate.request) = 'object'
        ORDER BY candidate.id LIMIT (p_limit - total) FOR UPDATE NOWAIT
    )
    UPDATE plane_owner.hypermesh_host_registrations r
    SET owner_sub = 'closed-installation:' || r.id::text, request = r.request - '_owner_membership'
    WHERE r.tenant_id = p_tenant AND r.id IN (SELECT id FROM batch);
    GET DIAGNOSTICS changed = ROW_COUNT;
    total := total + changed;

    -- Qualification consumers require an approval marker after personal erasure.
    -- Keep a run-local marker while removing the reviewer identity.
    WITH batch AS MATERIALIZED (
        SELECT candidate.id FROM plane_owner.hypermesh_onboarding_runs candidate
        WHERE candidate.tenant_id = p_tenant AND candidate.approved_by = ANY(actors)
        ORDER BY candidate.id LIMIT (p_limit - total) FOR UPDATE NOWAIT
    )
    UPDATE plane_owner.hypermesh_onboarding_runs r SET approved_by =
        CASE WHEN r.manifest->>'purpose' = 'lab-qualification-v1' AND r.approved_at IS NOT NULL
             THEN 'closed-review:' || r.id::text END,
        approved_at = CASE WHEN r.manifest->>'purpose' = 'lab-qualification-v1' THEN r.approved_at END
    WHERE r.tenant_id = p_tenant AND r.id IN (SELECT id FROM batch);
    GET DIAGNOSTICS changed = ROW_COUNT;
    total := total + changed;

    WITH batch AS MATERIALIZED (
        SELECT candidate.id FROM plane_owner.hypermesh_devices candidate
        WHERE candidate.tenant_id = p_tenant AND candidate.path_a->>'reviewed_by' = ANY(actors)
        ORDER BY candidate.id LIMIT (p_limit - total) FOR UPDATE NOWAIT
    )
    UPDATE plane_owner.hypermesh_devices d SET path_a = d.path_a - 'reviewed_by'
    WHERE d.tenant_id = p_tenant AND d.id IN (SELECT id FROM batch);
    GET DIAGNOSTICS changed = ROW_COUNT;
    total := total + changed;

    WITH batch AS MATERIALIZED (
        SELECT candidate.id FROM plane_owner.hypermesh_jobs candidate JOIN plane_owner.hypermesh_leases l
          ON l.tenant_id = candidate.tenant_id AND l.id = candidate.lease_id
        WHERE candidate.tenant_id = p_tenant AND l.renter_user_id = ANY(renters)
          AND l.status IN ('offered','ended','failed','refunded') AND candidate.status IN ('passed','failed')
          AND (candidate.ticket IS NOT NULL OR candidate.dispatch_skip_reason IS NOT NULL)
        ORDER BY candidate.id LIMIT (p_limit - total) FOR UPDATE OF candidate,l NOWAIT
    )
    UPDATE plane_owner.hypermesh_jobs j SET ticket = NULL, dispatch_skip_reason = NULL
    WHERE j.tenant_id = p_tenant AND j.id IN (SELECT id FROM batch);
    GET DIAGNOSTICS changed = ROW_COUNT;
    total := total + changed;

    WITH batch AS MATERIALIZED (
        SELECT candidate.lease_id FROM plane_owner.hypermesh_tickets candidate JOIN plane_owner.hypermesh_leases l
          ON l.tenant_id = candidate.tenant_id AND l.id = candidate.lease_id
        WHERE candidate.tenant_id = p_tenant AND l.renter_user_id = ANY(renters)
          AND l.status IN ('offered','ended','failed','refunded')
          AND candidate.status = 'revoked' AND candidate.exp <= transaction_timestamp()
        ORDER BY candidate.lease_id LIMIT (p_limit - total) FOR UPDATE OF candidate,l NOWAIT
    )
    DELETE FROM plane_owner.hypermesh_tickets t
    WHERE t.tenant_id = p_tenant AND t.lease_id IN (SELECT lease_id FROM batch);
    GET DIAGNOSTICS changed = ROW_COUNT;
    total := total + changed;

    WITH batch AS MATERIALIZED (
        SELECT candidate.id FROM plane_owner.hypermesh_tunnels candidate JOIN plane_owner.hypermesh_leases l
          ON l.tenant_id = candidate.tenant_id AND l.id = candidate.lease_id
        WHERE candidate.tenant_id = p_tenant AND l.renter_user_id = ANY(renters)
          AND l.status IN ('offered','ended','failed','refunded')
          AND (candidate.expires_at IS NULL OR candidate.expires_at <= transaction_timestamp())
        ORDER BY candidate.id LIMIT (p_limit - total) FOR UPDATE OF candidate,l NOWAIT
    )
    UPDATE plane_owner.hypermesh_tunnels t SET lease_id = NULL, expires_at = NULL
    WHERE t.tenant_id = p_tenant AND t.id IN (SELECT id FROM batch);
    GET DIAGNOSTICS changed = ROW_COUNT;

    RETURN QUERY SELECT total + changed, EXISTS (
        SELECT 1 FROM plane_owner.host_organization_bindings b WHERE b.tenant_id = p_tenant AND b.keycloak_sub = ANY(actors)
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_host_registrations r WHERE r.tenant_id = p_tenant AND r.owner_sub = ANY(actors)
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_onboarding_runs r WHERE r.tenant_id = p_tenant AND r.approved_by = ANY(actors)
        UNION ALL SELECT 1 FROM plane_owner.hypermesh_devices d WHERE d.tenant_id = p_tenant AND d.path_a->>'reviewed_by' = ANY(actors)
        UNION ALL
        SELECT 1 FROM plane_owner.hypermesh_leases l WHERE l.tenant_id = p_tenant AND l.renter_user_id = ANY(renters)
          AND (l.status NOT IN ('offered','ended','failed','refunded')
            OR EXISTS (SELECT 1 FROM plane_owner.hypermesh_jobs j WHERE j.tenant_id = p_tenant AND j.lease_id = l.id
                       AND (j.ticket IS NOT NULL OR j.dispatch_skip_reason IS NOT NULL OR j.status NOT IN ('passed','failed')))
            OR EXISTS (SELECT 1 FROM plane_owner.hypermesh_tickets t WHERE t.tenant_id = p_tenant AND t.lease_id = l.id)
            OR EXISTS (SELECT 1 FROM plane_owner.hypermesh_tunnels t WHERE t.tenant_id = p_tenant AND t.lease_id = l.id))
    );
    PERFORM set_config('app.current_tenant_id', coalesce(prior_tenant, ''), true);
END;
$$;

REVOKE ALL ON FUNCTION plane_owner.require_open_association_actor(),
    plane_owner.erase_test_personal_associations(text,timestamptz,uuid,bigint,integer) FROM PUBLIC;
"""


def install(connection):
    connection.exec_driver_sql(DDL)
    for name in ACTOR_TABLES:
        connection.exec_driver_sql(f"""
            CREATE OR REPLACE TRIGGER closure_association_actor
            BEFORE INSERT OR UPDATE ON plane_owner.{name}
            FOR EACH ROW EXECUTE FUNCTION plane_owner.require_open_association_actor();
            ALTER TABLE plane_owner.{name} ENABLE ALWAYS TRIGGER closure_association_actor;
        """)
