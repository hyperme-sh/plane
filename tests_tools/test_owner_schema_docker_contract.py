"""Owner-schema migrations must ship in both hypermesh runtime images."""

from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_HYPERMESH = _REPO_ROOT / "products" / "hypermesh"
_MIGRATIONS = _HYPERMESH / "src" / "hypermesh_service" / "migrations"
_COPY_LINE = (
    "COPY products/hypermesh/src/hypermesh_service/migrations/ /opt/owner-schema/"
)


def test_runtime_images_copy_the_full_owner_migration_bundle():
    sql_files = sorted(_MIGRATIONS.glob("*.sql"))
    assert sql_files
    numbers = {int(path.stem) for path in sql_files}
    assert numbers == set(range(1, max(numbers) + 1))
    for image in ("Dockerfile", "Dockerfile.core"):
        body = (_HYPERMESH / image).read_text()
        assert _COPY_LINE in body
        assert "ENV HYPERMESH_OWNER_SCHEMA_FILE=/opt/owner-schema/0001.sql" in body