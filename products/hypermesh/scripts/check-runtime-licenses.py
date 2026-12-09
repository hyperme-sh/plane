"""Require exact owner license bytes in the installed runtime distributions."""
from importlib.metadata import distribution
from pathlib import Path

for name, source in (
    ("hypermesh-service", "products/hypermesh/LICENSE"),
    ("host-binding-store", "products/hypermesh/contracts/LICENSE"),
):
    package = distribution(name)
    assert package.metadata["License-Expression"] == "Apache-2.0", name
    licenses = [path for path in package.files or []
                if str(path).endswith(".dist-info/licenses/LICENSE")]
    assert len(licenses) == 1, f"Missing installed license: {name}"
    assert package.locate_file(licenses[0]).read_bytes() == Path(source).read_bytes(), name
print("Installed plane and host-binding Apache license bytes verified")
