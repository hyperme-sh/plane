"""Resolve inherited source links inside the private Plane owner boundary."""

DISCOVERY = """
CREATE OR REPLACE FUNCTION plane_owner.discover_inherited_plane_closure_sources(
    p_subject text, p_closed_at timestamptz, p_tenant uuid, p_epoch bigint, p_limit integer
) RETURNS TABLE(matched integer, unresolved boolean, more boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    renter_ids uuid[];
    actors text[];
    prior_tenant text := current_setting('app.current_tenant_id', true);
BEGIN
    PERFORM test_authority.require_test_database();
    IF p_tenant IS NULL OR p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 100 THEN
        RAISE EXCEPTION 'Bounded tenant Plane inventory required' USING ERRCODE = '42501';
    END IF;
    SELECT s.renter_ids, s.actors INTO STRICT renter_ids, actors
    FROM user_owner.account_lock_split_financial_scope(p_subject, p_closed_at, p_tenant, p_epoch) AS s;
    IF renter_ids IS NULL OR actors IS NULL OR p_subject IS NULL OR NOT coalesce(p_subject = ANY(actors), false) THEN
        RAISE EXCEPTION 'Canonical Plane inventory scope required' USING ERRCODE = '42501';
    END IF;
    PERFORM set_config('app.current_tenant_id', p_tenant::text, true);

    RETURN QUERY
    WITH source_images AS (
        SELECT tableoid AS relation, to_jsonb(s) AS image, NULL::timestamptz AS issued_at
            FROM plane_owner.event_inbox s WHERE s.tenant_id = p_tenant
        UNION ALL SELECT tableoid, to_jsonb(s), NULL::timestamptz
            FROM plane_owner.service_outbox s WHERE s.tenant_id = p_tenant
        UNION ALL SELECT tableoid, to_jsonb(s), NULL::timestamptz
            FROM plane_owner.hypermesh_meter_admissions s WHERE s.tenant_id = p_tenant
        UNION ALL SELECT tableoid, to_jsonb(s), NULL::timestamptz
            FROM plane_owner.hypermesh_meter_readings s WHERE s.tenant_id = p_tenant
        UNION ALL SELECT tableoid, to_jsonb(s), NULL::timestamptz
            FROM plane_owner.hypermesh_meter_forwards s WHERE s.tenant_id = p_tenant
        UNION ALL SELECT tableoid, to_jsonb(s), s.issued_at
            FROM plane_owner.squad_bot_bindings s WHERE s.tenant_id = p_tenant
        UNION ALL SELECT tableoid, to_jsonb(s), NULL::timestamptz
            FROM plane_owner.visor_bots s WHERE s.tenant_id = p_tenant
        UNION ALL SELECT tableoid, to_jsonb(s), NULL::timestamptz
            FROM plane_owner.hypermesh_gateway_metrics s WHERE s.tenant_id = p_tenant
    ), projected AS (
        SELECT CASE WHEN s.relation = 'plane_owner.hypermesh_gateway_metrics'::regclass::oid THEN
                    jsonb_build_object('state', 'links', 'references',
                        CASE WHEN s.image->>'lease_id' IS NULL THEN '[]'::jsonb
                        ELSE jsonb_build_array(jsonb_build_object('lease_id', s.image->>'lease_id')) END)
               ELSE user_owner.account_split_inherited_references(s.relation, p_tenant, s.image)
               END AS projection,
               s.issued_at
        FROM source_images s
    ), classified AS (
        SELECT resolved.matches, resolved.unknown OR p.projection->>'state' IS DISTINCT FROM 'links' AS unknown
        FROM projected p
        CROSS JOIN LATERAL (
            SELECT coalesce(bool_or(link_state.value = 'matched'), false) AS matches,
                   coalesce(bool_or(link_state.value = 'unresolved'), false) AS unknown
            FROM jsonb_array_elements(p.projection->'references') AS ref(link)
            CROSS JOIN LATERAL (
                SELECT CASE
                    WHEN link ? 'lease_id' AND lease.id IS NOT NULL
                      AND (NOT (link ? 'billing_record_id') OR lease.billing_record_id = (link->>'billing_record_id')::uuid)
                      AND (NOT (link ? 'meter_reading_id') OR reading.id IS NOT NULL)
                      THEN CASE WHEN lease.renter_user_id = ANY(renter_ids) THEN 'matched' ELSE 'other' END
                    WHEN link ? 'squad_owner_key' AND account_link.owners = 1
                      THEN CASE WHEN account_link.owner_matches THEN 'matched' ELSE 'other' END
                    WHEN pg_input_is_valid(link->>'squad_account_owner_id', 'uuid')
                      THEN CASE WHEN (link->>'squad_account_owner_id')::uuid = ANY(renter_ids)
                                THEN 'matched' ELSE 'other' END
                    ELSE 'unresolved'
                END AS value
                FROM (VALUES (1)) AS anchor(n)
                LEFT JOIN plane_owner.hypermesh_leases lease
                  ON lease.tenant_id = p_tenant
                 AND lease.id = (link->>'lease_id')::uuid
                LEFT JOIN plane_owner.hypermesh_meter_readings reading
                  ON reading.tenant_id = p_tenant AND reading.lease_id = lease.id
                 AND reading.id = (link->>'meter_reading_id')::uuid
                CROSS JOIN LATERAL (
                    SELECT count(DISTINCT (a.owner_id, a.owner_sub)) AS owners,
                           bool_or(a.owner_id = ANY(renter_ids) OR a.owner_sub = ANY(actors)) AS owner_matches
                    FROM plane_owner.squad_account_links a
                    WHERE a.tenant_id = p_tenant AND a.sea_pubkey = link->>'squad_owner_key'
                      AND a.linked_at <= p.issued_at AND (a.revoked_at IS NULL OR a.revoked_at > p.issued_at)
                ) AS account_link
            ) AS link_state
        ) AS resolved
    )
    SELECT least(count(*) FILTER (WHERE c.matches), p_limit)::integer,
           coalesce(bool_or(c.unknown), false) OR EXISTS (
               SELECT 1 FROM plane_owner.crypto_agent_budgets AS budget
               WHERE budget.tenant_id = p_tenant AND budget.user_id IS NULL
           ) OR EXISTS (
               SELECT 1 FROM plane_owner.hypermesh_payment_callback_claims AS claim
               WHERE claim.tenant_id = p_tenant AND plane_owner.callback_claim_lease(
                   claim.tenant_id, claim.billing_record_id, claim.closure_lease_id
               ) IS NULL
           ), (count(*) FILTER (WHERE c.matches)) > p_limit
    FROM classified c;
    PERFORM set_config('app.current_tenant_id', coalesce(prior_tenant, ''), true);
END;
$$
"""

SIGNATURE = "discover_inherited_plane_closure_sources(text,timestamptz,uuid,bigint,integer)"
