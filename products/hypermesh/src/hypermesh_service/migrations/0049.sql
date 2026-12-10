-- Preserve historical rows and allow retiring an old link. New active rows use P-384.
ALTER TABLE squad_account_links
    DROP CONSTRAINT squad_account_links_sea_pubkey_check,
    ADD CONSTRAINT squad_account_links_sea_pubkey_check
        CHECK (revoked_at IS NOT NULL OR sea_pubkey ~ '^[A-Za-z0-9_-]{64}\.[A-Za-z0-9_-]{64}$') NOT VALID;

ALTER TABLE squad_bot_bindings
    DROP CONSTRAINT squad_bot_bindings_agent_pubkey_check,
    ADD CONSTRAINT squad_bot_bindings_agent_pubkey_check
        CHECK (revoked_at IS NOT NULL OR agent_pubkey ~ '^[A-Za-z0-9_-]{64}\.[A-Za-z0-9_-]{64}$') NOT VALID,
    DROP CONSTRAINT squad_bot_bindings_owner_sea_pubkey_check,
    ADD CONSTRAINT squad_bot_bindings_owner_sea_pubkey_check
        CHECK (revoked_at IS NOT NULL OR owner_sea_pubkey ~ '^[A-Za-z0-9_-]{64}\.[A-Za-z0-9_-]{64}$') NOT VALID;
