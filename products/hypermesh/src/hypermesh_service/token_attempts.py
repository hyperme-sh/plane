"""Lease-scoped quantity accounting. Monetary postings have a separate owner."""
from pydantic import BaseModel, ConfigDict, Field, model_validator


class TokenReservation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    task: str = Field(min_length=1, max_length=256)
    step: str = Field(min_length=1, max_length=256)
    model: str = Field(min_length=1, max_length=256)
    model_revision: str | None = Field(default=None, min_length=1, max_length=256)
    recipe: str = Field(pattern=r"^[0-9a-f]{64}$")
    input_source: str = Field(min_length=1, max_length=64)
    input_tokens: int = Field(ge=0, le=2**31-1)
    output_tokens: int = Field(ge=0, le=2**31-1)


class FinalUsage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    execution_id: str = Field(min_length=1, max_length=256)
    model: str = Field(min_length=1, max_length=256)
    model_revision: str | None = Field(default=None, min_length=1, max_length=256)
    recipe: str = Field(pattern=r"^[0-9a-f]{64}$")
    input_tokens: int = Field(ge=0, le=2**31-1)
    output_tokens: int = Field(ge=0, le=2**31-1)

    cached_input_tokens: int | None = Field(default=None, ge=0, le=2**31-1)
    reasoning_tokens: int | None = Field(default=None, ge=0, le=2**31-1)

    @model_validator(mode="after")
    def validate_subcounts(self):
        if self.cached_input_tokens is not None and self.cached_input_tokens > self.input_tokens:
            raise ValueError("cached input exceeds total input")
        if self.reasoning_tokens is not None and self.reasoning_tokens > self.output_tokens:
            raise ValueError("reasoning exceeds total output")
        return self


def accounting(row):
    reserved, actual = row
    return {"state": "final" if actual is not None else "reserved", "reserved": reserved, "actual": actual}
