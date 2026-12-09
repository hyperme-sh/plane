from contextlib import asynccontextmanager
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from hypermesh_service.models import HypermeshCatalogEntry
from hypermesh_service.s3rch_forum_test_catalog import ARTIFACT, TENANT, CatalogRefusal, apply, candidate, reconcile


# The complete Infra declaration shape with a synthetic host owner.
FIXTURE = {
    "schema_version": 1,
    "environment": "test",
    "tenant": "s3rch",
    "organization": "s3rch-primary",
    "host_owner": {
        "key": "fixture-owner",
        "id": "00000000-0000-4000-8000-000000000269",
        "email": "fixture-owner@example.invalid",
        "enabled": True,
        "tenant_context": "s3rch",
        "grants": [{"scope": "organization", "target": "s3rch-primary", "role": "member"}],
        "can_purchase_leases": False,
        "host_owner": True,
        "password_secret": "synthetic-reference-only",
    },
    "execution": {
        "container_mode": "unattended",
        "model_host": "J4012-1",
        "model_family": "qwen",
        "certification": {"class_id": "nx-volume", "pack_id": "pack-v1"},
        "model_artifact": {
            "catalog_id": "qwen-2.5-7b-q4",
            "digest": "sha256:65b8fcd92af6b4fefa935c625d1ac27ea29dcb6ee14589c55a8f115ceaaa1423",
            "size_bytes": 4683074240,
            "source_ref": "bartowski/Qwen2.5-7B-Instruct-GGUF@8c2fd26a844d07c5b88ba9b1fd61989effec8593/Qwen2.5-7B-Instruct-Q4_K_M.gguf",
            "benchmark_revision": "e1f4f5cead7f87786b0c92103cac9e12a17c22b5",
        },
    },
}


class ForumCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def test_standalone_reconcile_opens_and_disposes_the_owner_engine(self):
        from hypermesh_service import s3rch_forum_test_catalog as module

        engine = SimpleNamespace(dispose=AsyncMock())
        session = SimpleNamespace(execute=AsyncMock())

        @asynccontextmanager
        async def begin():
            yield session

        with (patch.dict("os.environ", {"HYPERMESH_DEPLOYMENT_TIER": "test"}),
              patch.object(module.settings, "database_url", "postgresql://owner.test/plane"),
              patch.object(module, "async_engine_from_url", return_value=engine) as connect,
              patch.object(module, "async_sessionmaker", return_value=SimpleNamespace(begin=begin)),
              patch.object(module, "set_current_tenant_id_guc", new_callable=AsyncMock) as scope,
              patch.object(module, "tenant_is_active", return_value=True),
              patch.object(module, "apply", new_callable=AsyncMock, side_effect=(False, True))):
            result = await reconcile(FIXTURE, "apply")
        connect.assert_called_once_with("postgresql://owner.test/plane")
        scope.assert_awaited_once_with(session, TENANT)
        engine.dispose.assert_awaited_once()
        self.assertTrue(result["changed"])

    async def test_declaration_error_is_reduced_to_a_fixed_stage(self):
        with patch.dict('os.environ', {'HYPERMESH_DEPLOYMENT_TIER': 'test'}):
            with self.assertRaisesRegex(CatalogRefusal, '^declaration$') as error:
                await reconcile(FIXTURE | {'tenant': 'private invalid input'}, 'apply')
        self.assertTrue(error.exception.__suppress_context__)

    def test_private_test_candidate_never_configures_selling_or_certifies(self):
        hardware, catalog = candidate(FIXTURE, "test")
        self.assertEqual(hardware["tenant_id"], TENANT)
        self.assertEqual(hardware["class_id"], "nx-volume")
        self.assertFalse(hardware["public_sku"])
        self.assertEqual(hardware["hourly_rate_cents"], 0)
        self.assertEqual(catalog["file_hash"], ARTIFACT["digest"])
        self.assertNotIn("certified", catalog)

    def test_older_fixture_without_certification_remains_compatible(self):
        execution = {key: value for key, value in FIXTURE["execution"].items() if key != "certification"}
        self.assertEqual(candidate(FIXTURE | {"execution": execution}, "test"), candidate(FIXTURE, "test"))

    def test_rejects_unknown_certification_scope(self):
        for key, value in (("class_id", "agx-large"), ("pack_id", "other-pack"), ("unexpected", True)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                execution = FIXTURE["execution"] | {
                    "certification": FIXTURE["execution"]["certification"] | {key: value},
                }
                candidate(FIXTURE | {"execution": execution}, "test")

    def test_rejects_foreign_tenant_host_and_digest(self):
        for key, value in (("tenant", "active"), ("environment", "production"), ("organization", "primary")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                candidate(FIXTURE | {key: value}, "test")
        for replacement in ({"model_host": "J4012-2"}, {"model_artifact": ARTIFACT | {"digest": "foreign"}}):
            with self.assertRaises(ValueError):
                candidate(FIXTURE | {"execution": FIXTURE["execution"] | replacement}, "test")
        with self.assertRaises(ValueError):
            candidate(FIXTURE, "prod")

    async def test_readiness_verifies_without_inserting(self):
        _, catalog = candidate(FIXTURE, "test")
        session = SimpleNamespace(scalar=AsyncMock(return_value=SimpleNamespace(**catalog, certified=True)))
        self.assertFalse(await apply(session, HypermeshCatalogEntry, "catalog_id", catalog, ready=True))
        self.assertEqual(session.scalar.await_count, 1)

    async def test_a_conflicting_candidate_refuses_after_absence_only_insert(self):
        _, catalog = candidate(FIXTURE, "test")
        conflict = SimpleNamespace(**(catalog | {"file_hash": "other"}))
        session = SimpleNamespace(scalar=AsyncMock(side_effect=[None, conflict]))
        with self.assertRaisesRegex(ValueError, "authority differs"):
            await apply(session, HypermeshCatalogEntry, "catalog_id", catalog, initial={"certified": False})
        self.assertEqual(session.scalar.await_count, 2)
