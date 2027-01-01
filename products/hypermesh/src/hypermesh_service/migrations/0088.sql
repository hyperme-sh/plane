-- Keep the existing enrollment FK. Only the automatic machine path can
-- additionally own a measured first reference for its physical Halo class.
ALTER TABLE hypermesh_onboarding_runs
    DROP CONSTRAINT ck_hm_native_machine_binding,
    ADD CONSTRAINT ck_hm_native_machine_binding CHECK (
        registration_id IS NOT NULL OR (
            agent_claim_id = id
            AND manifest->>'measurement_protocol' = 'vulkan-llama-bench-depth-v1'
            AND manifest->>'class_id' IN ('amd-ryzen-ai-max-395', 'amd-ryzen-ai-max-495')
            AND (manifest->>'purpose' = 'native-certification-v1' OR (
                manifest->>'purpose' = 'lab-qualification-v1'
                AND manifest @> '{"automatic":true,"reboot_recovery":true}'
                AND manifest->>'hardware_class_id' = manifest->>'class_id'
            ))
        ) IS TRUE
    );
