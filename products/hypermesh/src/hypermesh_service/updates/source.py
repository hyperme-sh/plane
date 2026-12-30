"""Channel manifest relay for host agent updates.

The plane reads ``channels/{channel}.json`` and attaches a read-only URL
to each artifact. It does not check the GPG signature or the sha256.
hypermesh-host does that after download. A bad hash in the blob is
relayed as written.

The storage layout uses ``HYPERMESH_UPDATE_STORAGE_ACCOUNT`` and
``HYPERMESH_UPDATE_CONTAINER`` from the deployment environment.

- ``channels/test.json`` and ``channels/prod.json`` are the only indexes.
  The publisher writes that object last. A missing index is "nothing
  published". This module does not list the container and does not read
  ``{channel}/current.json``.
- Artifact blobs are ``{channel}/{release_id}/{name}``. ``release_id``
  is required on the index and returned unchanged. A missing key is
  rejected. This module does not substitute ``version``. On test,
  ``release_id`` must equal ``{build}-{commit[:12]}`` exactly, not merely
  match that shape. On prod it must equal ``version``, which is ``X.Y.Z``.
- ``build`` is a JSON integer from 1 through the int64 maximum on both
  channels. It is returned unchanged. The host uses it for replay
  protection. This module does not compare it with a previous build.

A malformed index is rejected whole. Callers answer 503 and do not
return a partial artifact list. SAS query strings are not logged.

Artifact names match the host release assets (``release.json``,
``checksums.txt``, ``checksums.txt.sig``, ``checksums.txt.asc``,
``hypermesh-release.pub``, and ``hypermesh-agent_<version>_linux_{arm64,amd64}``).
"""

from __future__ import annotations

import json
import math
import logging
import os
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

from pydantic import BaseModel

logger = logging.getLogger("hypermesh_service.updates")

UpdateChannel = Literal["test", "prod"]
CHANNELS: frozenset[str] = frozenset({"test", "prod"})

DEFAULT_SAS_TTL_S = 600
MIN_SAS_TTL_S = 60
MAX_SAS_TTL_S = 3600
DEFAULT_RATE_LIMIT = 30
DEFAULT_RATE_WINDOW_S = 3600
DEFAULT_RETRY_AFTER_S = 60
MAX_MANIFEST_BYTES = 65_536
MAX_ARTIFACTS = 32
_MAX_INT64 = 2**63 - 1

ENV_ACCOUNT = "HYPERMESH_UPDATE_STORAGE_ACCOUNT"
ENV_CONTAINER = "HYPERMESH_UPDATE_CONTAINER"
ENV_SAS_TTL = "HYPERMESH_UPDATE_SAS_TTL_S"
ENV_RATE_LIMIT = "HYPERMESH_UPDATE_RATE_LIMIT"
ENV_RATE_WINDOW = "HYPERMESH_UPDATE_RATE_WINDOW_S"
ENV_RETRY_AFTER = "HYPERMESH_UPDATE_RETRY_AFTER_S"
ENV_CLIENT_ID = "HYPERMESH_UPDATE_MANAGED_IDENTITY_CLIENT_ID"

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,200}$")
_SHA = re.compile(r"^[0-9a-f]{64}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_PROD_RELEASE_ID = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
_INDEX_KEYS = frozenset({"channel", "version", "commit", "release_id", "build", "artifacts"})
_ARTIFACT_KEYS = frozenset({"name", "sha256", "size"})
_ACCOUNT = re.compile(r"^[a-z0-9]{3,24}$")
_CONTAINER = re.compile(r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")
_CLIENT_ID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_ARTIFACT_BLOB = re.compile(
    r"^(test|prod)/[A-Za-z0-9][A-Za-z0-9._+-]{0,63}/[A-Za-z0-9][A-Za-z0-9._+-]{0,200}$"
)
_SAS_MARKERS = ("sig=", "skoid=", "sktid=")
_URL_WITH_QUERY = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)

Clock = Callable[[], datetime]


class ReleaseNotFound(Exception):
    """``channels/{channel}.json`` is not in the container."""


class UpdateSourceUnavailable(Exception):
    """Storage cannot be read. ``args[0]`` is a reason code, never a URL."""


class ManifestRejected(UpdateSourceUnavailable):
    """The channel blob is not a usable index. The host should retry."""


class UpdateRateLimited(Exception):
    def __init__(self, retry_after: int) -> None:
        super().__init__("rate limited")
        self.retry_after = retry_after


class UpdateSourceCoolingDown(Exception):
    def __init__(self, retry_after: int) -> None:
        super().__init__("update source temporarily unavailable")
        self.retry_after = retry_after


class ArtifactStore(Protocol):
    """Read a manifest and mint a read-only URL. No account keys."""

    async def read_blob(self, name: str) -> bytes | None:
        """Return the blob body, or None when that blob does not exist."""

    async def read_only_url(self, name: str, *, expires_at: datetime) -> str:
        """URL that can GET this blob until ``expires_at`` and nothing else.

        The query string is a credential. Callers must not log it.
        """


class AgentUpdateArtifact(BaseModel):
    name: str
    sha256: str
    size: int
    url: str


class AgentUpdateResponse(BaseModel):
    channel: UpdateChannel
    version: str
    commit: str
    release_id: str
    build: int
    artifacts: list[AgentUpdateArtifact]


@dataclass(frozen=True)
class _Artifact:
    name: str
    sha256: str
    size: int
    blob: str


@dataclass(frozen=True)
class ParsedManifest:
    version: str
    commit: str
    release_id: str
    build: int
    artifacts: list[_Artifact]


@dataclass(frozen=True)
class UpdateSettings:
    account: str
    container: str
    sas_ttl_s: int = DEFAULT_SAS_TTL_S
    rate_limit: int = DEFAULT_RATE_LIMIT
    rate_window_s: int = DEFAULT_RATE_WINDOW_S
    retry_after_s: int = DEFAULT_RETRY_AFTER_S
    client_id: str = ""


class UnavailableArtifactStore:
    """Configured-off or import-failed store. Every call is 503."""

    def __init__(self, reason: str) -> None:
        self._reason = reason

    async def read_blob(self, name: str) -> bytes | None:
        del name
        raise UpdateSourceUnavailable(self._reason)

    async def read_only_url(self, name: str, *, expires_at: datetime) -> str:
        del name, expires_at
        raise UpdateSourceUnavailable(self._reason)

    async def aclose(self) -> None:
        return None


class DeviceUpdateLimiter:
    """In-process ceiling keyed by device id. One box cannot spend another's budget."""

    def __init__(self, *, limit: int, window_s: float, clock: Callable[[], float] | None = None) -> None:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        if window_s <= 0:
            raise ValueError("window_s must be positive")
        self._limit = limit
        self._window = float(window_s)
        self._clock = clock or time.monotonic
        self._hits: dict[uuid.UUID, list[float]] = {}
        self._retry_at: dict[uuid.UUID, float] = {}

    def allow(self, device_id: uuid.UUID, *, now: float | None = None) -> float:
        clock = self._clock() if now is None else now
        retry_at = self._retry_at.get(device_id, 0)
        if retry_at > clock:
            raise UpdateSourceCoolingDown(math.ceil(retry_at - clock))
        self._retry_at.pop(device_id, None)
        hits = [stamp for stamp in self._hits.get(device_id, []) if stamp > clock - self._window]
        if len(hits) >= self._limit:
            self._hits[device_id] = hits
            raise UpdateRateLimited(max(1, math.ceil(min(hits) + self._window - clock)))
        hits.append(clock)
        self._hits[device_id] = hits
        return clock

    def source_failed(self, device_id: uuid.UUID, reservation: float, *, retry_after: int) -> None:
        """Return failed source work to the quota, while pacing recovery probes."""
        hits = self._hits.get(device_id, [])
        if reservation in hits:
            hits.remove(reservation)
        self._retry_at[device_id] = self._clock() + retry_after


class UpdateSource:
    """Relay one channel. Integrity stays on the host."""

    def __init__(
        self,
        store: ArtifactStore,
        *,
        sas_ttl: timedelta,
        clock: Clock | None = None,
    ) -> None:
        if sas_ttl <= timedelta(0) or sas_ttl > timedelta(seconds=MAX_SAS_TTL_S):
            raise ValueError("sas_ttl must be between 1 second and 1 hour")
        self._store = store
        self._sas_ttl = sas_ttl
        self._clock = clock or (lambda: datetime.now(UTC))

    async def aclose(self) -> None:
        close = getattr(self._store, "aclose", None)
        if close is not None:
            await close()

    async def release(self, channel: str) -> AgentUpdateResponse:
        if channel not in CHANNELS:
            raise ManifestRejected("channel")
        raw = await self._store.read_blob(manifest_blob(channel))
        if raw is None:
            raise ReleaseNotFound(channel)
        parsed = parse_manifest(raw, channel)
        expires_at = self._expires_at()
        # Sign every artifact before building the response. A failure here
        # raises and the caller returns 503 with no artifact list.
        signed: list[AgentUpdateArtifact] = []
        for artifact in parsed.artifacts:
            url = await self._store.read_only_url(artifact.blob, expires_at=expires_at)
            signed.append(
                AgentUpdateArtifact(
                    name=artifact.name,
                    sha256=artifact.sha256,
                    size=artifact.size,
                    url=url,
                )
            )
        return AgentUpdateResponse(
            channel=channel,  # type: ignore[arg-type]
            version=parsed.version,
            commit=parsed.commit,
            release_id=parsed.release_id,
            build=parsed.build,
            artifacts=signed,
        )

    async def channel_build(self, channel: str) -> tuple[int, datetime] | None:
        read = getattr(self._store, "read_timed_manifest", None)
        result = await read(manifest_blob(channel)) if read is not None else None
        if result is None:
            return None
        raw, published_at = result
        return parse_manifest(raw, channel).build, published_at

    async def public_index(self, channel: str) -> dict:
        """Public release identity only; no SAS, device or tenant information."""
        raw = await self._store.read_blob(manifest_blob(channel))
        if raw is None:
            raise ReleaseNotFound(channel)
        parsed = parse_manifest(raw, channel)
        required = {"release.json", "checksums.txt", "checksums.txt.sig",
                    f"hypermesh-deploy_{parsed.version}_linux_arm64",
                    f"hypermesh-deploy_{parsed.version}_linux_amd64"}
        if not required.issubset({item.name for item in parsed.artifacts}):
            raise ManifestRejected("installer_artifacts")
        return {"channel": channel, "version": parsed.version, "commit": parsed.commit,
                "build": parsed.build, "release_id": parsed.release_id}

    async def public_artifact(self, channel: str, release_id: str, name: str) -> str:
        """Allow only published installer/agent artifacts, never arbitrary blobs."""
        if not public_release_id(channel, release_id):
            raise ReleaseNotFound(channel)
        raw = await self._store.read_blob(f"{channel}/{release_id}/release.json")
        if raw is None:
            raise ReleaseNotFound(channel)
        try:
            meta = json.loads(raw)
            version, commit, build = meta["version"], meta["commit"], meta["build"]
            if (not isinstance(version, str) or _PROD_RELEASE_ID.fullmatch(version) is None
                    or not isinstance(commit, str) or _COMMIT.fullmatch(commit) is None
                    or meta["channel"] != channel
                    or _positive_int(build, "build") != build
                    or _release_id(meta, channel, version, build, commit) != release_id):
                raise ValueError()
        except (ValueError, KeyError, TypeError):
            raise ManifestRejected("release_metadata") from None
        allowed = {"release.json", "checksums.txt", "checksums.txt.sig", "checksums.txt.asc",
                   "bootstrap.py", "hypermesh-release.pub", "platforms.json"}
        allowed.update(f"hypermesh-{kind}_{version}_{target}"
                       for kind in ("agent", "deploy")
                       for target in ("linux_arm64", "linux_amd64", "darwin_arm64"))
        if name not in allowed:
            raise ReleaseNotFound(channel)
        return await self._store.read_only_url(
            f"{channel}/{release_id}/{name}", expires_at=self._expires_at())

    def _expires_at(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            raise UpdateSourceUnavailable("clock")
        return now.astimezone(UTC) + self._sas_ttl


@dataclass
class AgentUpdateRuntime:
    source: UpdateSource
    limiter: DeviceUpdateLimiter
    retry_after_s: int

    async def aclose(self) -> None:
        await self.source.aclose()


def manifest_blob(channel: str) -> str:
    if channel not in CHANNELS:
        raise ManifestRejected("channel")
    return f"channels/{channel}.json"


def public_release_id(channel: str, release_id: str) -> bool:
    pattern = r"[1-9][0-9]{0,18}-[0-9a-f]{12}" if channel == "test" else r"[0-9]+\.[0-9]+\.[0-9]+"
    return channel in CHANNELS and len(release_id) <= 64 and re.fullmatch(pattern, release_id) is not None


def is_manifest_blob(name: str) -> bool:
    if name in {manifest_blob(channel) for channel in CHANNELS}:
        return True
    parts = name.split("/")
    return (len(parts) == 3 and parts[2] == "release.json"
            and public_release_id(parts[0], parts[1]))


def is_artifact_blob(name: str) -> bool:
    return _ARTIFACT_BLOB.fullmatch(name) is not None


def _plain_file_name(name: object) -> str:
    """One path segment. No separators and no ``..``."""

    if (
        not isinstance(name, str)
        or _NAME.fullmatch(name) is None
        or name in {".", ".."}
        or ".." in name
        or "/" in name
        or "\\" in name
        or "\x00" in name
    ):
        raise ManifestRejected("name")
    return name


def _positive_int(value: object, reason: str) -> int:
    """JSON integer from 1 through int64 max. Bool is not an int here."""

    if isinstance(value, bool) or not isinstance(value, int):
        raise ManifestRejected(reason)
    if value < 1 or value > _MAX_INT64:
        raise ManifestRejected(reason)
    return value


def _release_id(
    body: dict[str, object], channel: str, version: str, build: int, commit: str
) -> str:
    """Index ``release_id`` as written. A missing or mismatched key is rejected."""

    if "release_id" not in body:
        raise ManifestRejected("release_id")
    release_id = body["release_id"]
    if not isinstance(release_id, str):
        raise ManifestRejected("release_id")
    if channel == "test":
        if release_id != f"{build}-{commit[:12]}":
            raise ManifestRejected("release_id")
    elif channel == "prod":
        if _PROD_RELEASE_ID.fullmatch(release_id) is None or release_id != version:
            raise ManifestRejected("release_id")
    else:
        raise ManifestRejected("channel")
    return release_id


def parse_manifest(raw: bytes, channel: str) -> ParsedManifest:
    """Turn the index bytes into artifact rows. Does not hash any artifact blob.

    A bad index raises ``ManifestRejected`` before any row is returned.
    """

    if channel not in CHANNELS:
        raise ManifestRejected("channel")
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_MANIFEST_BYTES:
        raise ManifestRejected("size")
    try:
        body = json.loads(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ManifestRejected("json") from None
    if not isinstance(body, dict):
        raise ManifestRejected("shape")
    if set(body) - _INDEX_KEYS:
        raise ManifestRejected("unknown")
    declared = body.get("channel")
    if not isinstance(declared, str) or declared != channel:
        raise ManifestRejected("channel")
    version = body.get("version")
    commit = body.get("commit")
    if not isinstance(version, str) or _VERSION.fullmatch(version) is None:
        raise ManifestRejected("version")
    if not isinstance(commit, str) or _COMMIT.fullmatch(commit) is None:
        raise ManifestRejected("commit")
    if "build" not in body:
        raise ManifestRejected("build")
    build = _positive_int(body["build"], "build")
    release_id = _release_id(body, channel, version, build, commit)
    rows = body.get("artifacts")
    if not isinstance(rows, list) or not rows or len(rows) > MAX_ARTIFACTS:
        raise ManifestRejected("artifacts")
    parsed: list[_Artifact] = []
    seen: set[str] = set()
    for item in rows:
        if not isinstance(item, dict):
            raise ManifestRejected("artifact")
        if set(item) - _ARTIFACT_KEYS:
            raise ManifestRejected("unknown")
        name = _plain_file_name(item.get("name"))
        if name in seen:
            raise ManifestRejected("name")
        digest = item.get("sha256")
        size = item.get("size")
        if not isinstance(digest, str) or _SHA.fullmatch(digest) is None:
            raise ManifestRejected("sha256")
        if isinstance(size, bool) or not isinstance(size, int) or size < 1 or size > _MAX_INT64:
            raise ManifestRejected("size")
        blob = f"{channel}/{release_id}/{name}"
        if not is_artifact_blob(blob):
            raise ManifestRejected("blob")
        seen.add(name)
        parsed.append(_Artifact(name=name, sha256=digest, size=size, blob=blob))
    return ParsedManifest(
        version=version,
        commit=commit,
        release_id=release_id,
        build=build,
        artifacts=parsed,
    )


def _bounded_int(name: str, default: int, low: int, high: int) -> int:
    raw = os.environ.get(name, "").strip()
    if raw == "":
        return default
    try:
        value = int(raw, 10)
    except ValueError:
        logger.warning("agent updates: %s is not an integer; using %s", name, default)
        return default
    if value < low or value > high:
        logger.warning(
            "agent updates: %s is outside %s-%s; using %s", name, low, high, default
        )
        return default
    return value


def load_update_settings() -> UpdateSettings:
    """Account and container names only. No storage key and no connection string."""

    return UpdateSettings(
        account=os.environ.get(ENV_ACCOUNT, "").strip(),
        container=os.environ.get(ENV_CONTAINER, "").strip(),
        sas_ttl_s=_bounded_int(ENV_SAS_TTL, DEFAULT_SAS_TTL_S, MIN_SAS_TTL_S, MAX_SAS_TTL_S),
        rate_limit=_bounded_int(ENV_RATE_LIMIT, DEFAULT_RATE_LIMIT, 1, 10_000),
        rate_window_s=_bounded_int(ENV_RATE_WINDOW, DEFAULT_RATE_WINDOW_S, 1, 86_400),
        retry_after_s=_bounded_int(ENV_RETRY_AFTER, DEFAULT_RETRY_AFTER_S, 1, 3_600),
        client_id=os.environ.get(ENV_CLIENT_ID, "").strip(),
    )


def _container_ok(name: str) -> bool:
    return "--" not in name and _CONTAINER.fullmatch(name) is not None


def resolve_artifact_store(settings: UpdateSettings | None = None) -> ArtifactStore:
    cfg = settings if settings is not None else load_update_settings()
    if not cfg.account or not cfg.container:
        logger.info("agent updates disabled: storage account or container is empty")
        return UnavailableArtifactStore("not_configured")
    if (
        _ACCOUNT.fullmatch(cfg.account) is None
        or not _container_ok(cfg.container)
        or (cfg.client_id and _CLIENT_ID.fullmatch(cfg.client_id) is None)
    ):
        logger.warning("agent updates disabled: storage config is invalid")
        return UnavailableArtifactStore("bad_config")
    try:
        from hypermesh_service.updates.azure_blob import AzureUserDelegationStore
    except Exception:
        logger.warning("agent updates disabled: storage client import failed")
        return UnavailableArtifactStore("storage_unreachable")
    return AzureUserDelegationStore(
        account=cfg.account,
        container=cfg.container,
        client_id=cfg.client_id or None,
    )


def resolve_agent_updates(settings: UpdateSettings | None = None) -> AgentUpdateRuntime:
    cfg = settings if settings is not None else load_update_settings()
    store = resolve_artifact_store(cfg)
    archive = os.environ.get("HYPERMESH_TEST_HOST_ARCHIVE")
    if archive and os.environ.get("HYPERMESH_DEPLOYMENT_TIER") == "test":
        from pathlib import Path
        from .github_test import GitHubTestStore

        store = GitHubTestStore(Path(archive), store)
    return AgentUpdateRuntime(
        source=UpdateSource(
            store,
            sas_ttl=timedelta(seconds=cfg.sas_ttl_s),
        ),
        limiter=DeviceUpdateLimiter(limit=cfg.rate_limit, window_s=cfg.rate_window_s),
        retry_after_s=cfg.retry_after_s,
    )


def redact_sas_urls(text: str) -> str:
    """Drop the query string from URLs that carry a blob SAS."""

    def _sub(match: re.Match[str]) -> str:
        url = match.group(0)
        lower = url.lower()
        if not any(marker in lower for marker in _SAS_MARKERS):
            return url
        base, sep, _query = url.partition("?")
        if not sep:
            return url
        return base

    return _URL_WITH_QUERY.sub(_sub, text)


def _might_carry_sas(record: logging.LogRecord) -> bool:
    parts: list[object] = [record.msg]
    args = record.args
    if isinstance(args, dict):
        parts.extend(args.values())
    elif isinstance(args, tuple):
        parts.extend(args)
    for part in parts:
        if isinstance(part, str) and any(marker in part.lower() for marker in _SAS_MARKERS):
            return True
    return False


def install_sas_log_redaction() -> None:
    """Redact SAS query strings on every log record created after this call."""

    current = logging.getLogRecordFactory()
    if getattr(current, "_hypermesh_sas_redaction", False):
        return

    def factory(*args, **kwargs):  # type: ignore[no-untyped-def]
        record = current(*args, **kwargs)
        if not _might_carry_sas(record):
            return record
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        cleaned = redact_sas_urls(rendered)
        record.msg = cleaned
        record.args = ()
        return record

    factory._hypermesh_sas_redaction = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(factory)
