"""Scanner ingress and inspection reports are purpose-authenticated, never browser claims."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ScanDetails(BaseModel):
    sha256: str | None = Field(
        default=None, max_length=64, pattern=r"^[0-9a-fA-F]{64}$"
    )


class ScanData(BaseModel):
    correlationId: UUID
    blobUri: str = Field(max_length=1024)
    eTag: str = Field(min_length=1, max_length=128)
    scanFinishedTimeUtc: datetime
    scanResultType: Literal["No threats found", "Malicious", "Error", "Not Scanned"]
    scanResultDetails: ScanDetails | None = None

    @field_validator("scanFinishedTimeUtc")
    @classmethod
    def aware(cls, value):
        if value.tzinfo is None:
            raise ValueError("Scan timestamps must include a timezone")
        return value


class ScanEvent(BaseModel):
    id: UUID
    topic: str = Field(min_length=1, max_length=512)
    eventType: Literal["Microsoft.Security.MalwareScanningResult"]
    data: ScanData
    dataVersion: Literal["1.0"]


class InspectedFile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=128)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(gt=0, le=50_000_000_000, strict=True)
    version_id: str = Field(min_length=1, max_length=256)
    etag: str = Field(min_length=1, max_length=128)


class InspectionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claim_id: UUID
    files: list[InspectedFile] = Field(default_factory=list, max_length=64)
    status: Literal["detected", "unsupported", "failed"]
    reason: str = Field(min_length=1, max_length=128, pattern=r"^[a-z0-9_]+$")
    format: Literal["gguf"] | None = None
    architecture: str | None = Field(default=None, max_length=64)
    interfaces: list[Literal["completion", "chat"]] = Field(
        default_factory=list, max_length=2
    )
    context_length: int | None = Field(default=None, gt=0, le=16_777_216)
    parser_version: Literal["gguf-static-v1"] = "gguf-static-v1"
    tensor_count: int | None = Field(default=None, gt=0, le=65536)
    parameter_count: int | None = Field(default=None, gt=0, le=50_000_000_000_000)
    weights_bytes: int | None = Field(default=None, gt=0, le=50_000_000_000)
    tensor_types: list[int] = Field(default_factory=list, max_length=14)
    tokenizer: str | None = Field(default=None, max_length=64)
    quantization: int | None = Field(default=None, ge=0, le=1024)
    license_metadata: str | None = Field(default=None, max_length=512)


def scan_state(row) -> str:
    """Only evidence matching every sealed ETag can release an inspection job."""
    if getattr(row, "scan_state", None) == "limited":
        return "limited"
    if row.state != "sealed" or not row.sealed_files:
        return "pending"
    statuses = []
    for file in row.sealed_files:
        matches = [
            event
            for event in row.scan_evidence or []
            if event["blob_path"] == file["blob_path"]
            and event["etag"].strip('"') == file["etag"].strip('"')
        ]
        if not matches:
            statuses.append("pending")
        elif any(event["result"] == "Malicious" for event in matches):
            statuses.append("blocked")
        else:
            # Delivery order is not scan order. A later failed scan closes the gate;
            # only a newer verified clean result can reopen it. Malware is sticky.
            latest = max(
                matches, key=lambda event: datetime.fromisoformat(event["finished_at"])
            )
            statuses.append(
                "clean"
                if latest["result"] == "No threats found"
                and latest.get("sha256") == file["expected_sha256"]
                else "error"
            )
    if "blocked" in statuses:
        return "blocked"
    if "error" in statuses:
        return "error"
    return "clean" if all(status == "clean" for status in statuses) else "pending"
