"""Read the public Host archive selected by TEST deployment automation."""

import json
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from .source import (
    MAX_MANIFEST_BYTES, ArtifactStore, ManifestRejected, UpdateSourceUnavailable,
    is_artifact_blob, parse_manifest, public_release_id,
)


class GitHubTestStore:
    def __init__(self, path: Path, other: ArtifactStore):
        self.path = path
        self.other = other

    async def aclose(self):
        close = getattr(self.other, "aclose", None)
        if close:
            await close()

    def snapshot(self, release_id: str | None = None) -> tuple[bytes, datetime]:
        try:
            path = self.path if release_id is None else self.path.with_name(release_id + ".json")
            with path.open("rb") as stream:
                raw = stream.read(MAX_MANIFEST_BYTES + 1)
        except FileNotFoundError:
            if release_id is not None:
                raise
            raise UpdateSourceUnavailable("storage_unreachable") from None
        except OSError:
            raise UpdateSourceUnavailable("storage_unreachable") from None
        if len(raw) > MAX_MANIFEST_BYTES:
            raise ManifestRejected("size")
        try:
            record = json.loads(raw)
            published = datetime.fromisoformat(record["published_at"])
            index = json.dumps(record["channel"], separators=(",", ":")).encode()
        except (KeyError, ValueError, TypeError, RecursionError):
            raise ManifestRejected("json") from None
        if published.tzinfo is None:
            raise ManifestRejected("clock")
        parsed = parse_manifest(index, "test")
        required = {"release.json", "checksums.txt", "checksums.txt.sig"}
        required.update(f"hypermesh-{kind}_{parsed.version}_{platform}"
                        for kind in ("agent", "deploy")
                        for platform in ("linux_arm64", "linux_amd64", "darwin_arm64"))
        if not required.issubset({item.name for item in parsed.artifacts}):
            raise ManifestRejected("artifacts")
        return index, published

    async def read_timed_manifest(self, name: str):
        if name == "channels/test.json":
            return self.snapshot()
        read = getattr(self.other, "read_timed_manifest", None)
        return await read(name) if read else None

    async def read_blob(self, name: str) -> bytes | None:
        if name == "channels/test.json":
            return self.snapshot()[0]
        if name.startswith("test/"):
            parts = name.split("/")
            if len(parts) != 3 or parts[2] != "release.json" or not public_release_id("test", parts[1]):
                return None
            try:
                index, _ = self.snapshot(parts[1])
            except FileNotFoundError:
                return None
            release = parse_manifest(index, "test")
            return index if name == f"test/{release.release_id}/release.json" else None
        return await self.other.read_blob(name)

    async def read_only_url(self, name, *, expires_at):
        if not name.startswith("test/"):
            return await self.other.read_only_url(name, expires_at=expires_at)
        if not is_artifact_blob(name):
            raise ManifestRejected("blob")
        _, release_id, filename = name.split("/")
        if not public_release_id("test", release_id) or ".." in filename or filename == ".":
            raise ManifestRejected("blob")
        # Use the ID from the parsed snapshot even if a new build arrives mid-response.
        return ("https://github.com/hyperme-sh/host/releases/download/"
                f"test-{release_id}/{quote(filename, safe='')}")
