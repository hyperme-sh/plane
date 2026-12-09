from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest


check_candidate_version = runpy.run_path(
    str(Path(__file__).with_name("check-version-policy.py"))
)["check_candidate_version"]


class RolloutVersionPolicyTest(unittest.TestCase):
    def test_admission_always_checks_the_candidate_and_fresh_wheel(self):
        workflow = Path(__file__).resolve().parents[1] / ".github/workflows/release-admission.yml"
        text = workflow.read_text()
        jobs = text.split("jobs:\n", 1)[1]
        self.assertTrue(jobs.startswith("  rollout-admission:\n"))
        admission = jobs.split("    steps:\n", 1)[0]
        self.assertNotIn("    if:", admission)
        self.assertNotIn("    needs:", admission)
        self.assertIn('--candidate-version "$REQUESTED_VERSION"', jobs)
        self.assertIn("check-wheel", jobs)

    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        package = self.root / "products/hypermesh/pyproject.toml"
        package.parent.mkdir(parents=True)
        package.write_text('[project]\nversion = "0.2.1"\n', encoding="utf-8")
    def test_accepts_the_current_version_with_or_without_tag_prefix(self):
        for requested in ("0.2.1", "v0.2.1"):
            with self.subTest(requested=requested):
                check_candidate_version(self.root, requested)

    def test_rejects_a_different_package_version(self):
        with self.assertRaisesRegex(ValueError, "versions must agree"):
            check_candidate_version(self.root, "v0.2.2")

    def test_rejects_a_malformed_version(self):
        with self.assertRaisesRegex(ValueError, "exact release version"):
            check_candidate_version(self.root, "v0.02.1")
