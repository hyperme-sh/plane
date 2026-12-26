-- A relay controller owns the tenant, independent of the policy generation.
-- Leave existing policies unclaimed. The relay must acquire before use.
ALTER TABLE stream_policies
    ADD COLUMN controller_id uuid,
    ADD COLUMN cleanup_only boolean NOT NULL DEFAULT false,
    ADD COLUMN controller_until timestamptz,
    ADD CONSTRAINT stream_controller_pair
        CHECK ((controller_id IS NULL) = (controller_until IS NULL));
