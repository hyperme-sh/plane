-- Managed machine identities have a device row, never an installer registration.
ALTER TABLE hypermesh_onboarding_runs
    ALTER COLUMN registration_id DROP NOT NULL,
    ADD CONSTRAINT ck_hm_native_machine_binding CHECK (
        registration_id IS NOT NULL OR (
            agent_claim_id = id
            AND manifest->>'purpose' = 'native-certification-v1'
            AND manifest->>'measurement_protocol' = 'vulkan-llama-bench-depth-v1'
            AND manifest->>'class_id' IN ('amd-ryzen-ai-max-395', 'amd-ryzen-ai-max-495')
        ) IS TRUE
    );
