ALTER TABLE hypermesh_tunnels
    ADD COLUMN revoked_at timestamptz,
    ADD COLUMN revoked_by text,
    ADD COLUMN revoke_reason varchar(64);

-- Concurrent retries and writes from older replicas must retain the first audit.
CREATE FUNCTION preserve_hypermesh_tunnel_revocation_audit() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status = 'revoked' OR OLD.revoked_at IS NOT NULL THEN
        NEW.revoked_at := OLD.revoked_at;
        NEW.revoked_by := OLD.revoked_by;
        NEW.revoke_reason := OLD.revoke_reason;
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER preserve_tunnel_revocation_audit
BEFORE UPDATE ON hypermesh_tunnels
FOR EACH ROW EXECUTE FUNCTION preserve_hypermesh_tunnel_revocation_audit();
