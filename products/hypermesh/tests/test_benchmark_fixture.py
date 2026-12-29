from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from hypermesh_service.benchmark_fixture import initial_drafts, matching_revision


def test_independent_benchmark_candidates():
    from hypermesh_service.onboarding_certification import source_ok

    drafts = initial_drafts()
    assert len({row["model_id"] for row in drafts}) == 5
    assert {row["classes"][0]: row["runtime"] for row in drafts} == {
        "agx-large": "nvidia", "nx-volume": "nvidia", "apple-silicon": "metal",
        "amd-ryzen-ai-max-395": "vulkan", "amd-ryzen-ai-max-495": "vulkan",
    }
    for draft in drafts:
        assert source_ok(draft["source_ref"])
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
    # Approval.validate_verifier rejects changed pins during schema validation.
    with pytest.raises(ValidationError, match="Verifier does not match"):
        matching_revision(draft, [item])
    # A missing enrollment passes the schema but fails require_inputs.
    monkeypatch.delenv("PLANE_FLEET_ED25519_PUBLIC_KEY")
    with pytest.raises(HTTPException) as error:
        matching_revision(draft, [item])
    assert error.value.status_code == 422


def test_halo_runtime_matches_own_policy(monkeypatch):
    import json

    monkeypatch.setenv("PLANE_FLEET_ED25519_PUBLIC_KEY", "a" * 64)
    monkeypatch.setenv("HYPERMESH_RUNTIME_IMAGE_REPOSITORIES", '["ghcr.io/example/vulkan"]')
    draft = initial_drafts()[3]
    item = draft | dict(revision_id=str(uuid4()), bundles=["thin-v1"], automatic_bundle="thin-v1",
                        runtime_image="ghcr.io/example/vulkan:latest",
                        approval=dict(algorithm="Ed25519", verifier_public_key="a" * 64, task="chat",
                                      runner_version="test", min_sample_ms=1000, min_rate=1,
                                      runtime_sha256="b" * 64))
    target = draft["classes"][0]
    for digest in ("b", "c"):
        monkeypatch.setenv("HYPERMESH_NATIVE_VULKAN_POLICY",
                           json.dumps({target: {"runtime_sha256": digest * 64}}))
        if digest == "b":
            assert matching_revision(draft, [item]).runtime == "vulkan"
        else:
            with pytest.raises(ValueError, match="Stale Vulkan"):
                matching_revision(draft, [item])


@pytest.mark.parametrize("index", [2, 3, 4])
def test_channel_fixture_without_native_pins(monkeypatch, index):
    monkeypatch.setenv("PLANE_FLEET_ED25519_PUBLIC_KEY", "a" * 64)
    draft = initial_drafts()[index]
    metal = draft["runtime"] == "metal"
    item = draft | dict(revision_id=str(uuid4()), bundles=["pack-v1"], automatic_bundle="pack-v1",
                        approval=dict(algorithm="Ed25519", verifier_public_key="a" * 64, task="chat",
                                      runner_version="host-fleet-metal-decode-v1" if metal else "host-fleet-decode-v1",
                                      min_sample_ms=60000, min_rate=1))
    if not metal:
        item["runtime_image"] = "ghcr.io/hyperme-sh/llama-runtime:latest-vulkan"
    assert matching_revision(draft, [item]).approval.runtime_sha256 is None
    item["runtime_image"] = "ghcr.io/hyperme-sh/llama-runtime:latest"
    with pytest.raises(ValueError):
        matching_revision(draft, [item])


def test_startup_scoped_to_test(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from hypermesh_service import benchmark_fixture as fixture

    url = "postgresql+psycopg://plane_runtime@postgres:5432/plane"
    persist = SimpleNamespace(engine=SimpleNamespace(url=fixture.make_url(url)))
    monkeypatch.setattr(fixture, "database", lambda env: fixture.make_url(url))
    monkeypatch.setattr(fixture, "aliases", lambda: ["macmini-1"])
    monkeypatch.setattr(fixture, "configured_network", lambda: "hyperme.sh")
    apply = AsyncMock(return_value="registered")
    monkeypatch.setattr(fixture, "apply_candidate", apply)
    monkeypatch.setenv("PLANE_TEST_BENCHMARK_ADMIN", fixture.ADMIN)
    monkeypatch.setenv("PLANE_ORACLES_ASSIGNMENT_ENVIRONMENT", "test")
    monkeypatch.setenv("PLANE_ORACLES_ASSIGNMENT_TENANT", str(fixture.MARKETPLACE_TENANT_ID))
    monkeypatch.setenv("PLANE_TEST_REVIEWED_REVISIONS", "[]")
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "production")
    asyncio.run(fixture.reconcile_fixture(persist, url))
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    asyncio.run(fixture.reconcile_fixture(persist, url + "-other"))
    apply.assert_not_awaited()
    asyncio.run(fixture.reconcile_fixture(persist, url))
    apply.assert_awaited_once()
    assert apply.await_args.args[1]["classes"] == ["apple-silicon"]


@pytest.mark.parametrize("index", [0, 1])
def test_reviewed_jetson_runtime_refresh(monkeypatch, index):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from hypermesh_service.initial_benchmarks import require_runtime_update, runtime_update

    monkeypatch.setenv("PLANE_FLEET_ED25519_PUBLIC_KEY", "a" * 64)
    draft = initial_drafts()[index]
    old_id = uuid4()
    item = draft | dict(revision_id=str(uuid4()), previous_revision_id=str(old_id),
                        bundles=["thin-v1"], automatic_bundle="thin-v1",
                        approval=dict(algorithm="Ed25519", verifier_public_key="a" * 64, task="chat",
                                      runner_version="test", min_sample_ms=1000, min_rate=1,
                                      runtime_sha256="b" * 64))
    body = matching_revision(draft, [item])
    terms = body.model_dump(mode="json")
    assert "previous_revision_id" not in terms
    terms["revision_id"] = str(old_id)
    previous = SimpleNamespace(id=old_id, kind="model", terms=terms, subject="fixture",
                               owner_id=None, cancelled_at=None)
    assert not runtime_update(previous, body, "fixture")
    terms["approval"]["runtime_sha256"] = "c" * 64
    assert runtime_update(previous, body, "fixture")
    assert not runtime_update(previous, body, "other")
    channel = body.model_copy(update={"approval": body.approval.model_copy(update={"runtime_sha256": None})})
    assert "runtime_sha256" not in channel.model_dump(mode="json")["approval"]
    assert body.model_dump(mode="json")["approval"]["runtime_sha256"] == "b" * 64
    assert runtime_update(previous, channel, "fixture")
    previous.cancelled_at = "cancelled"
    assert not runtime_update(previous, channel, "fixture")
    previous.cancelled_at = None
    scope = SimpleNamespace(subject="fixture", tenant=uuid4(), network="hyperme.sh")
    previous.tenant_id, previous.network = scope.tenant, scope.network
    plan = SimpleNamespace(cancelled_at=None, subject="fixture",
                           terms={"automatic_class": body.classes[0], "action": {"bundle": "thin-v1"}})
    result = Mock()
    result.all.return_value = [plan]
    session = AsyncMock()
    session.scalars.return_value = result
    session.get.side_effect = [previous, None, previous, previous, previous]
    asyncio.run(require_runtime_update(session, scope, body, old_id))
    with pytest.raises(HTTPException, match="historical"):
        asyncio.run(require_runtime_update(session, scope, body, old_id))
    plan.cancelled_at = True
    with pytest.raises(HTTPException, match="active predecessor"):
        asyncio.run(require_runtime_update(session, scope, body, old_id))
    terms["approval"]["min_rate"] = 2
    assert not runtime_update(previous, body, "fixture")
    with pytest.raises(ValueError):
        matching_revision(draft, [item | {"previous_revision_id": item["revision_id"]}])
