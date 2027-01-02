-- Unknown until a verified provider response. Never infer from billing metadata.
ALTER TABLE billing_records ADD COLUMN stripe_livemode boolean;

CREATE FUNCTION preserve_billing_stripe_mode() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.stripe_livemode IS NOT NULL AND NEW.stripe_livemode IS DISTINCT FROM OLD.stripe_livemode THEN
        RAISE EXCEPTION 'Stripe mode is immutable' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER billing_stripe_mode_immutable
BEFORE UPDATE ON billing_records
FOR EACH ROW EXECUTE FUNCTION preserve_billing_stripe_mode();
