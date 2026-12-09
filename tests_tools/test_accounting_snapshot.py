"""Plane consumes controlplane-accounting from its standalone repository."""
from pathlib import Path


def test_accounting_depends_on_standalone_repository():
    text = (Path(__file__).resolve().parents[1] / "products/hypermesh/pyproject.toml").read_text()
    assert "github.com/hyperme-sh/controlplane-accounting.git" in text
    assert "packages/controlplane-accounting" not in text