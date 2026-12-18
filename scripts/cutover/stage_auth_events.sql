CREATE TEMP TABLE auth_event_counts (sent bigint NOT NULL, received bigint NOT NULL) ON COMMIT DROP;
CREATE TEMP TABLE auth_sent (
    id uuid PRIMARY KEY, tenant_id uuid NOT NULL, envelope jsonb NOT NULL,
    created_at timestamptz NOT NULL, delivered_at timestamptz NOT NULL,
    CHECK ((envelope->>'service' = 'auth-service') IS TRUE),
    CHECK ((envelope->>'tenant_id' = tenant_id::text) IS TRUE)
) ON COMMIT DROP;
CREATE TEMP TABLE auth_received (
    event_id uuid PRIMARY KEY, tenant_id uuid NOT NULL, envelope jsonb NOT NULL,
    received_at timestamptz NOT NULL,
    CHECK ((envelope->>'tenant_id' = tenant_id::text) IS TRUE)
) ON COMMIT DROP;
