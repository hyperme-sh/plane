-- Anonymous provider statistics shared across tenants. No payer or card identifiers.
CREATE TABLE payment_card_country_counts (
    livemode boolean NOT NULL,
    platform text NOT NULL,
    settled_at timestamptz NOT NULL,
    cards bigint NOT NULL CHECK (cards > 0),
    international bigint NOT NULL CHECK (international BETWEEN 0 AND cards),
    PRIMARY KEY (livemode, platform, settled_at)
);
REVOKE ALL ON payment_card_country_counts FROM PUBLIC;
