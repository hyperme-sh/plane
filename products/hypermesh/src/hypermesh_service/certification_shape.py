"""Derive a hardware shape independently of software and enrollment identity."""
import hashlib
import json
import re
import unicodedata

from pydantic import BaseModel, ConfigDict, Field, field_validator


BRONZE_GENERIC_CLASS = "bronze-generic"


def normalize_model(value: str) -> str:
    value = " ".join(unicodedata.normalize("NFKC", value).casefold().split())
    if not value or any(unicodedata.category(char).startswith("C") for char in value):
        raise ValueError("Hardware model must identify a CPU or GPU")
    return value


class CertificationShape(BaseModel):
    """Exact installed capacity in bytes. An empty GPU list means CPU-only."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    cpu: str = Field(min_length=1, max_length=160)
    gpus: tuple[str, ...] = Field(max_length=32)
    memory_bytes: int = Field(strict=True, gt=0, le=1 << 56)

    @field_validator("cpu")
    @classmethod
    def cpu_model(cls, value: str) -> str:
        return normalize_model(value)

    @field_validator("gpus")
    @classmethod
    def gpu_models(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(len(gpu) > 160 for gpu in value):
            raise ValueError("GPU model is too long")
        return tuple(sorted(normalize_model(gpu) for gpu in value))

    @property
    def signature(self) -> str:
        canonical = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return "sha256:" + hashlib.sha256(("hypermesh-hardware-shape-v1:" + canonical).encode()).hexdigest()

    @property
    def name(self) -> str:
        def slug(model: str) -> str:
            return re.sub(r"[^a-z0-9]+", "-", model).strip("-")[:24] or "hardware"

        cpu = slug(self.cpu)
        gpu = slug(self.gpus[0]) if self.gpus else "cpu-only"
        return f"{cpu}-{gpu}-{self.memory_bytes}-bytes-{self.signature[-12:]}"


def reconcile_shape_intake(device, approved: bool | None):
    """Apply shape approval to the already authenticated host's intake."""
    if not device.enrolled or device.archived_at is not None:
        return device
    intake = device.path_a
    if intake.intake_result not in {"pending", "accepted"}:
        return device
    signature = device.hardware_shape_signature
    bound = intake.approved_shape_signature
    if approved is True and signature:
        if bound == signature and intake.intake_result == "accepted":
            return device
        update = {"intake_result": "accepted", "approved_shape_signature": signature}
    elif signature:
        # Unknown hardware enters Bronze. Preserve explicit intake rejection.
        if intake.intake_result == "accepted" and (bound is None or (approved is None and bound == signature)):
            return device
        update = {"intake_result": "accepted", "approved_shape_signature": None}
    else:
        return device
    return device.model_copy(update={"path_a": intake.model_copy(update=update)})
