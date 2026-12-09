"""Public rate documentation describes configuration inputs."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_documents_both_required_platform_rate_inputs():
    readme = (ROOT / "products/hypermesh/README.md").read_text()
    assert "`HYPERMESH_TAKE_BPS_P1`" in readme
    assert "`HYPERMESH_TAKE_BPS_P2`" in readme
