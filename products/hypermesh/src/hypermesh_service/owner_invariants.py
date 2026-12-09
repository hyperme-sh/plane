"""Current owner-local database guards, installed by the explicit owner bundle."""

PIN_GUARD_SQL = """
CREATE FUNCTION hypermesh_personal_model_wait(
    p_subject text, p_tenant uuid, p_model_closed_at timestamptz)
    RETURNS boolean LANGUAGE plpgsql AS $$
    BEGIN
        IF to_regprocedure('public.account_personal_model_erasure_allowed(text,uuid,timestamptz)') IS NULL THEN
            RETURN false;
        END IF;
        RETURN public.account_personal_model_erasure_allowed(p_subject, p_tenant, p_model_closed_at);
    END $$;

CREATE FUNCTION hypermesh_private_lease_pin_immutable() RETURNS trigger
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
"""

OWNER_INVARIANTS = PIN_GUARD_SQL + """

CREATE TRIGGER hypermesh_private_lease_pin_immutable
        BEFORE UPDATE ON hypermesh_leases
        FOR EACH ROW EXECUTE FUNCTION hypermesh_private_lease_pin_immutable();

CREATE OR REPLACE FUNCTION hm_guard_model_revision_delete() RETURNS trigger AS $$
        BEGIN
            IF OLD.state <> 'deleted' THEN
                RAISE EXCEPTION USING MESSAGE = 'model revision ' || OLD.id::text || ' has not finished storage cleanup', ERRCODE = 'restrict_violation';
            END IF;
            RETURN OLD;
        END $$ LANGUAGE plpgsql;

CREATE TRIGGER hm_model_revision_delete_guard BEFORE DELETE
        ON hypermesh_model_revisions FOR EACH ROW EXECUTE FUNCTION hm_guard_model_revision_delete();

CREATE FUNCTION hm_protection_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_TABLE_NAME = 'hypermesh_leases' THEN
        IF NEW.protection_policy_version <> OLD.protection_policy_version
           OR NEW.protection_requirements <> OLD.protection_requirements THEN
          RAISE EXCEPTION 'lease protection policy is immutable';
        END IF;
      ELSE
        IF (to_jsonb(NEW) - ARRAY['revoked_at','revoked_by','revocation_reason'])
           <> (to_jsonb(OLD) - ARRAY['revoked_at','revoked_by','revocation_reason'])
           OR (OLD.revoked_at IS NOT NULL AND to_jsonb(NEW) <> to_jsonb(OLD)) THEN
          RAISE EXCEPTION 'protection approval is immutable';
        END IF;
      END IF;
      RETURN NEW;
    END $$;

CREATE TRIGGER protection_immutable BEFORE UPDATE ON hypermesh_leases FOR EACH ROW EXECUTE FUNCTION hm_protection_immutable();

CREATE TRIGGER protection_immutable BEFORE UPDATE ON hypermesh_protection_approvals FOR EACH ROW EXECUTE FUNCTION hm_protection_immutable();

CREATE POLICY site_token_lookup_by_hash ON hypermesh_site_tokens FOR SELECT USING (secret_hash = nullif(current_setting('app.site_token_hash', true), ''));

CREATE FUNCTION hm_self_use_immutable() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
        IF TG_OP = 'UPDATE' AND NEW.self_use IS DISTINCT FROM OLD.self_use THEN
            RAISE EXCEPTION 'Lease self-use mode cannot change';
        END IF;
        IF NEW.self_use AND (NEW.reserved_hours <> 1 OR NEW.purpose <> 'renter'
            OR NEW.billing_record_id IS NOT NULL OR COALESCE(NEW.gross_cents, 0) <> 0
            OR COALESCE(NEW.payment_amount_atoms, 0) <> 0 OR NEW.payment_test_credit_available) THEN
            RAISE EXCEPTION 'Self-use cannot charge or extend';
        END IF;
        RETURN NEW;
    END $$;

CREATE TRIGGER self_use_immutable BEFORE INSERT OR UPDATE ON hypermesh_leases
        FOR EACH ROW EXECUTE FUNCTION hm_self_use_immutable();
"""

OWNER_INVARIANTS += """
CREATE FUNCTION hm_lab_designation_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Lab designation receipts cannot change';
END $$;
CREATE TRIGGER lab_designation_immutable BEFORE UPDATE OR DELETE ON hypermesh_lab_host_designations
    FOR EACH ROW EXECUTE FUNCTION hm_lab_designation_immutable();
"""
