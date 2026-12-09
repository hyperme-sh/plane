ALTER TABLE hypermesh_orders
    ADD COLUMN financial_activity_at timestamptz,
    ADD COLUMN financial_retain_until timestamptz,
    ADD CONSTRAINT ck_hypermesh_orders_financial_clock CHECK (
        (financial_activity_at IS NULL AND financial_retain_until IS NULL) OR (financial_activity_at IS NOT NULL AND financial_retain_until IS NOT NULL AND financial_retain_until > financial_activity_at)
    );
CREATE INDEX ix_hypermesh_orders_financial_due ON hypermesh_orders(financial_retain_until);

ALTER TABLE hypermesh_fills
    ADD COLUMN financial_activity_at timestamptz,
    ADD COLUMN financial_retain_until timestamptz,
    ADD CONSTRAINT ck_hypermesh_fills_financial_clock CHECK (
        (financial_activity_at IS NULL AND financial_retain_until IS NULL) OR (financial_activity_at IS NOT NULL AND financial_retain_until IS NOT NULL AND financial_retain_until > financial_activity_at)
    );
CREATE INDEX ix_hypermesh_fills_financial_due ON hypermesh_fills(financial_retain_until);
