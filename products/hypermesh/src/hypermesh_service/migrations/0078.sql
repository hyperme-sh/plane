-- Preserve the first outcome across Auth retries, including rejected bindings.
CREATE TABLE IF NOT EXISTS user_wallet_commands (
    id uuid PRIMARY KEY,
    payload_hash char(64) NOT NULL,
    result jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
