-- The prior schema required a wallet and atom balance on every row.
ALTER TABLE payment_allocations
    ADD COLUMN payout_rail text NOT NULL DEFAULT 'usdc',
    ALTER COLUMN host_wallet DROP NOT NULL,
    ALTER COLUMN net_usdc_atoms DROP NOT NULL,
    ADD CONSTRAINT payment_allocations_rail CHECK (
        (payout_rail='usdc' AND host_wallet IS NOT NULL AND net_usdc_atoms IS NOT NULL)
        OR (payout_rail='usd' AND host_wallet IS NULL AND net_usdc_atoms IS NULL)
    );
ALTER TABLE payment_obligations
    ADD COLUMN payout_rail text NOT NULL DEFAULT 'usdc',
    ALTER COLUMN host_wallet DROP NOT NULL,
    ALTER COLUMN net_usdc_atoms DROP NOT NULL,
    ADD CONSTRAINT payment_obligations_rail CHECK (
        (payout_rail='usdc' AND host_wallet IS NOT NULL AND net_usdc_atoms IS NOT NULL)
        OR (payout_rail='usd' AND host_wallet IS NULL AND net_usdc_atoms IS NULL)
    );
ALTER TABLE payment_allocation_refunds
    ADD COLUMN payout_rail text NOT NULL DEFAULT 'usdc',
    ALTER COLUMN original_net_usdc_atoms DROP NOT NULL,
    ADD CONSTRAINT payment_refunds_rail CHECK (
        (payout_rail='usdc' AND original_net_usdc_atoms IS NOT NULL)
        OR (payout_rail='usd' AND original_net_usdc_atoms IS NULL)
    );
