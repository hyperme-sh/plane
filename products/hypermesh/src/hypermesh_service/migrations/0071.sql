-- Opaque ciphertext transport, independent of directory or tenant identity.
CREATE TABLE sociacl_lane_messages (
    channel text NOT NULL,
    lane_id text NOT NULL CHECK (lane_id ~ '^[0-9a-f]{64}$'),
    message_id text NOT NULL CHECK (message_id ~ '^[0-9a-f]{64}$'),
    ciphertext bytea NOT NULL,
    byte_size integer GENERATED ALWAYS AS (octet_length(ciphertext)) STORED,
    created_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (channel, lane_id, message_id),
    CHECK ((channel = 'first-contact' AND octet_length(ciphertext) BETWEEN 94 AND 8192)
        OR (channel = 'contact-lanes' AND octet_length(ciphertext) BETWEEN 32 AND 65536)),
    CHECK (expires_at > created_at AND expires_at <= created_at + interval '7 days')
);
CREATE INDEX sociacl_lane_expiry ON sociacl_lane_messages (channel, expires_at);
REVOKE ALL ON sociacl_lane_messages FROM PUBLIC;
