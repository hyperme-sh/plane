from uuid import uuid4

import pytest

from hypermesh_service.benchmark_fixture import initial_drafts, matching_revision


def test_independent_benchmark_candidates():
    drafts = initial_drafts()
    assert len({row["model_id"] for row in drafts}) == 5
    assert {row["classes"][0]: row["runtime"] for row in drafts} == {
        "agx-large": "nvidia", "nx-volume": "nvidia", "apple-silicon": "metal",
        "amd-ryzen-ai-max-395": "vulkan", "amd-ryzen-ai-max-495": "vulkan",
    }
    for draft in drafts:
        assert "approval" not in draft
        assert matching_revision(draft, []) is None
        with pytest.raises(ValueError, match="Candidate mismatch"):
            matching_revision(draft, [draft | {"classes": ["other"]}])


def test_fixture_requires_matching_approval(monkeypatch):
    monkeypatch.setenv("PLANE_FLEET_ED25519_PUBLIC_KEY", "a" * 64)
    draft = initial_drafts()[0]
    item = draft | dict(revision_id=str(uuid4()), bundles=["thin-v1"], automatic_bundle="thin-v1",
                        approval=dict(algorithm="Ed25519", verifier_public_key="a" * 64, task="chat",
                                      runner_version="test", min_sample_ms=1000, min_rate=1,
                                      runtime_sha256="b" * 64))
    assert matching_revision(draft, [item]).model_id == draft["model_id"]
    with pytest.raises(ValueError):
        matching_revision(draft, [item, item])
    monkeypatch.setenv("PLANE_FLEET_ED25519_PUBLIC_KEY", "c" * 64)
    with pytest.raises(ValueError):
        matching_revision(draft, [item])
