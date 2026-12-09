ALTER TABLE hypermesh_leases
    ADD COLUMN checkout_session_id varchar(255),
    ADD COLUMN payout_terms jsonb,
    ADD COLUMN processing_fee_binding jsonb,
    ADD COLUMN host_certified_at_start boolean,
    ADD COLUMN financial_activity_at timestamptz,
    ADD COLUMN financial_retain_until timestamptz,
    ADD CONSTRAINT ck_hypermesh_leases_financial_clock CHECK (
        (financial_activity_at IS NULL AND financial_retain_until IS NULL) OR (financial_activity_at IS NOT NULL AND financial_retain_until IS NOT NULL AND financial_retain_until > financial_activity_at)
    );
CREATE INDEX ix_hypermesh_leases_financial_due ON hypermesh_leases(financial_retain_until);

CREATE FUNCTION hm_payout_terms_immutable() RETURNS trigger
    LANGUAGE plpgsql AS $$ BEGIN
        IF NEW.payout_terms IS DISTINCT FROM OLD.payout_terms THEN
            RAISE EXCEPTION 'Frozen payout terms cannot change';
        END IF;
        RETURN NEW;
    END $$;

CREATE TRIGGER payout_terms_immutable
        BEFORE UPDATE ON hypermesh_leases
        FOR EACH ROW EXECUTE FUNCTION hm_payout_terms_immutable();

CREATE FUNCTION hm_processing_fee_immutable() RETURNS trigger
    LANGUAGE plpgsql AS $$ BEGIN
        IF OLD.processing_fee_binding IS NOT NULL AND (
            NEW.processing_fee_binding IS NULL OR
            (NEW.processing_fee_binding - 'capture') IS DISTINCT FROM (OLD.processing_fee_binding - 'capture') OR
            (OLD.processing_fee_binding ? 'capture' AND
             NEW.processing_fee_binding->'capture' IS DISTINCT FROM OLD.processing_fee_binding->'capture')
        ) THEN
            RAISE EXCEPTION 'Frozen processing fee terms cannot change';
        END IF;
        RETURN NEW;
    END $$;

CREATE TRIGGER processing_fee_immutable BEFORE UPDATE ON hypermesh_leases
        FOR EACH ROW EXECUTE FUNCTION hm_processing_fee_immutable();

CREATE FUNCTION hm_lease_certification_immutable() RETURNS trigger
    LANGUAGE plpgsql AS $$ BEGIN
        IF (OLD.activated_at IS NOT NULL OR OLD.host_certified_at_start IS NOT NULL)
           AND NEW.host_certified_at_start IS DISTINCT FROM OLD.host_certified_at_start THEN
            RAISE EXCEPTION 'Activation certification receipt cannot change';
        END IF;
        RETURN NEW;
    END $$;

CREATE TRIGGER lease_certification_immutable
        BEFORE UPDATE ON hypermesh_leases
        FOR EACH ROW EXECUTE FUNCTION hm_lease_certification_immutable();
