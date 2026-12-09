"""Keep the closure inventory aligned with the canonical Plane schema."""

import json
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1] / "products/hypermesh/src/hypermesh_service"


class ClosureSourceContract(unittest.TestCase):
    def test_inventory_matches_current_owner_migrations(self):
        inventory = json.loads((ROOT / "closure_sources.json").read_text())
        installer = (ROOT / "schema_startup.py").read_text() + (ROOT / "owner_version.py").read_text()
        canonical_resources = {"0001.sql", *re.findall(r"""with_name\(["'](\d+\.sql)["']\)""", installer)}
        tables = set()
        for path in sorted((ROOT / "migrations").glob("*.sql")):
            if path.name not in canonical_resources:
                continue
            for action, table in re.findall(
                r"(?im)^\s*(CREATE|DROP)\s+TABLE\s+(?:IF (?:NOT )?EXISTS\s+)?(\w+)",
                path.read_text(),
            ):
                if action.upper() == "CREATE":
                    tables.add(table)
                else:
                    tables.discard(table)
        self.assertEqual(inventory["producers"], ["hypermesh"])
        self.assertEqual(inventory["owner_schema"], "plane_owner")
        self.assertEqual(set(inventory["relations"]), tables)
        self.assertTrue(tables.isdisjoint(inventory["historical_relations_absent"]))
        self.assertEqual(inventory["status"], "unregistered")
