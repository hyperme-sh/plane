CREATE OR REPLACE FUNCTION hypermesh_personal_model_wait(
    p_subject text, p_tenant uuid, p_model_closed_at timestamptz)
    RETURNS boolean LANGUAGE plpgsql AS $$
    BEGIN
        IF to_regprocedure('public.account_personal_model_erasure_allowed(text,uuid,timestamptz)') IS NULL THEN
            RETURN false;
        END IF;
        RETURN public.account_personal_model_erasure_allowed(p_subject, p_tenant, p_model_closed_at);
    END $$;

CREATE OR REPLACE FUNCTION hypermesh_private_lease_pin_immutable() RETURNS trigger
    LANGUAGE plpgsql AS $$
    DECLARE cleanup_ack jsonb; record_created_at timestamptz;
    BEGIN
        IF OLD.private_model IS NOT NULL AND NEW.private_model IS DISTINCT FROM OLD.private_model THEN
            IF NEW.private_model IS NOT NULL
               AND OLD.private_model ? 'target'
               AND NEW.private_model = (OLD.private_model - 'target')
               AND (to_jsonb(NEW) - 'private_model') = (to_jsonb(OLD) - 'private_model')
               AND OLD.status IN ('offered', 'ended', 'failed', 'refunded') THEN
                SELECT jsonb_path_query_first(r.lifecycle_audit,
                    '$[*] ? (@.actor == "operations" && @.action == "deleted" && @.reason == "Exact version inventory has no live blobs")'),
                    r.created_at
                    INTO cleanup_ack, record_created_at
                    FROM hypermesh_model_validations v
                    JOIN hypermesh_model_revisions r ON r.id = v.revision_id AND r.tenant_id = v.tenant_id
                    JOIN hypermesh_model_owner_closures c ON c.tenant_id = r.tenant_id AND c.owner_sub = r.owner_sub
                    WHERE v.id = (OLD.private_model->>'validation_id')::uuid
                      AND v.tenant_id = OLD.tenant_id
                      AND v.target_sha256 = OLD.private_model->>'target_sha256'
                      AND v.owner_sub = r.owner_sub
                      AND r.state = 'deleted'
                      AND NOT r.retention_hold
                      AND (r.retain_until IS NULL OR r.retain_until <= clock_timestamp())
                      AND (c.closed_at <= clock_timestamp() - interval '89 days'
                           OR hypermesh_personal_model_wait(r.owner_sub, r.tenant_id, c.closed_at))
                      AND r.lifecycle_audit @> '[{"actor":"operations","action":"deleted","reason":"Exact version inventory has no live blobs"}]'::jsonb
                      AND jsonb_typeof(r.lifecycle_audit) = 'array'
                    FOR SHARE OF v, r, c;
                IF FOUND AND cleanup_ack IS NOT NULL
                   AND (cleanup_ack->>'at') ~ '(Z|[+-][0-9]{2}:[0-9]{2})$'
                   AND (cleanup_ack->>'at')::timestamptz >= record_created_at
                   AND (cleanup_ack->>'at')::timestamptz <= clock_timestamp()
                THEN
                    RETURN NEW;
                END IF;
            END IF;
            RAISE EXCEPTION 'Private lease model pin is immutable';
        END IF;
        RETURN NEW;
    END $$;

