-- An identifier belongs to a tenant across commitments. Never discard or
-- arbitrarily choose between duplicates during an upgrade.
CREATE UNIQUE INDEX uq_billing_tenant_usage_identifier
    ON billing_records (tenant_id, (metadata->>'usage_identifier'))
    WHERE metadata->>'usage_identifier' IS NOT NULL;
