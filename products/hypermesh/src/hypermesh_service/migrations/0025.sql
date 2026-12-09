-- Shorten safety retention without changing the immutable baseline identity.
-- Review closure must never reset a deadline. Delayed/replayed submissions use
-- the earlier event time, while future client timestamps cannot extend it.
CREATE FUNCTION safety_flag_delete_after(category text, created_at timestamptz,
    occurred_at timestamptz, review_closed_at timestamptz)
RETURNS timestamptz LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN category = 'csam'
        THEN least(created_at, occurred_at) + interval '8760 hours'
        ELSE least(least(created_at, occurred_at) + interval '720 hours', review_closed_at)
    END
$$;

ALTER POLICY safety_flag_retention_select ON hypermesh_safety_flags USING (
    current_setting('app.safety_flag_retention',true) = 'on'
    AND safety_flag_delete_after(category,created_at,occurred_at,review_closed_at) <= now()
);
ALTER POLICY safety_flag_retention_delete ON hypermesh_safety_flags USING (
    current_setting('app.safety_flag_retention',true) = 'on'
    AND safety_flag_delete_after(category,created_at,occurred_at,review_closed_at) <= now()
);

-- Preserve old writers' response contract during rolling upgrades while making
-- their close operation remove non-CSAM records in the same transaction too.
CREATE FUNCTION remove_closed_safety_flag() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.category <> 'csam' AND NEW.review_closed_at IS NOT NULL THEN
        DELETE FROM hypermesh_safety_flags WHERE id=NEW.id AND tenant_id=NEW.tenant_id;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER remove_closed_safety_flag AFTER INSERT OR UPDATE ON hypermesh_safety_flags
    FOR EACH ROW EXECUTE FUNCTION remove_closed_safety_flag();

-- Payload-free retry markers survive deletion only through the original event
-- retention horizon. No tenant, subject, lease or flagged text is retained here.
CREATE TABLE safety_flag_retry_markers (
    id uuid PRIMARY KEY,
    expires_at timestamptz NOT NULL
);
CREATE INDEX safety_flag_retry_markers_expiry ON safety_flag_retry_markers(expires_at);
-- The migration role owns this table but deliberately has NOBYPASSRLS.
-- The schema-upgrade transaction holds the owner lock; ALTER TABLE takes an
-- exclusive table lock until commit. Restore forced RLS before leaving it.
ALTER TABLE hypermesh_safety_flags NO FORCE ROW LEVEL SECURITY;
INSERT INTO safety_flag_retry_markers(id,expires_at)
    SELECT id, greatest(created_at,occurred_at) +
        CASE WHEN category='csam' THEN interval '8760 hours' ELSE interval '720 hours' END
    FROM hypermesh_safety_flags;
ALTER TABLE hypermesh_safety_flags FORCE ROW LEVEL SECURITY;

CREATE FUNCTION suppress_safety_flag_retry() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE claimed uuid;
BEGIN
    -- Future timestamps cannot create an unbounded replay horizon. A small skew
    -- allowance preserves independently clocked gateways during rolling updates.
    IF NEW.occurred_at > now() + interval '5 minutes'
       OR safety_flag_delete_after(NEW.category,NEW.created_at,NEW.occurred_at,NULL) <= now() THEN
        RETURN NULL;
    END IF;
    INSERT INTO safety_flag_retry_markers(id,expires_at)
        VALUES (NEW.id, greatest(NEW.created_at,NEW.occurred_at) +
            CASE WHEN NEW.category='csam' THEN interval '8760 hours' ELSE interval '720 hours' END)
        ON CONFLICT DO NOTHING RETURNING id INTO claimed;
    IF claimed IS NULL THEN RETURN NULL; END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER suppress_safety_flag_retry BEFORE INSERT ON hypermesh_safety_flags
    FOR EACH ROW EXECUTE FUNCTION suppress_safety_flag_retry();
