ALTER TABLE hypermesh_model_revisions
    ADD COLUMN inactivity_anchor_at timestamptz,
    ADD COLUMN inactivity_notice_at timestamptz,
    ADD COLUMN inactivity_delete_after timestamptz;
