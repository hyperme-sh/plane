"""Bounded upload manifest; client declarations are never inspection evidence."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_REVISION_BYTES = 50_000_000_000
MAX_FILES = 64


class UploadFile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(
        min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$"
    )
    size_bytes: int = Field(gt=0, le=MAX_REVISION_BYTES)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class RevisionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    name: str = Field(min_length=1, max_length=128)
    license: str = Field(min_length=1, max_length=64)
    files: list[UploadFile] = Field(min_length=1, max_length=MAX_FILES)

    @model_validator(mode="after")
    def bounded_manifest(self):
        names = [file.name.casefold() for file in self.files]
        if len(set(names)) != len(names):
            raise ValueError("File names must be unique, ignoring case")
        if sum(file.size_bytes for file in self.files) > MAX_REVISION_BYTES:
            raise ValueError("Revisions above 50 GB require v1+ support")
        # These are accepted upload candidates, not claims of runnable support.
        allowed = (".gguf", ".safetensors", ".onnx", ".json", ".model")
        if any(not name.endswith(allowed) for name in names):
            raise ValueError("Only weight and declarative companion files are accepted")
        if not any(name.endswith((".gguf", ".safetensors", ".onnx")) for name in names):
            raise ValueError("At least one weight file is required")
        return self


class RevisionView(BaseModel):
    revision_id: UUID
    name: str
    license: str
    files: list[UploadFile]
    state: Literal["uploading", "sealed", "aborted", "expired", "revoked", "deleting", "deleted"]
    expires_at: datetime
    created_at: datetime
    sealed_at: datetime | None
    revoked_at: datetime | None = None
    delete_requested_at: datetime | None = None
    retain_until: datetime | None = None
    retention_hold: bool = False
    inactivity_anchor_at: datetime | None = None
    inactivity_notice_at: datetime | None = None
    inactivity_delete_after: datetime | None = None
    scan_status: Literal["pending", "clean", "blocked", "error", "limited"] = "pending"
    inspection: dict | None = None


class FileGrant(BaseModel):
    name: str
    upload_url: str = Field(repr=False)
    upload_token: str | None = Field(default=None, repr=False)
    block_bytes: int = 8 * 1024 * 1024


class UploadGrants(BaseModel):
    revision_id: UUID
    expires_at: datetime
    files: list[FileGrant]
