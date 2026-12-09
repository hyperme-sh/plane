"""Deployment-approved runtime images. Browser inputs select a profile, never code."""

import json
import os
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from hypermesh_service.private_models.admission_contracts import ModelConfiguration
from hypermesh_service.runtime_images import normalize_runtime_image, runtime_image


class RuntimeProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    class_id: Literal["agx-large", "nx-volume"]
    backend: Literal["cuda-jetson"] = "cuda-jetson"
    runtime: Literal["nvidia"] = "nvidia"
    image_ref: str = Field(max_length=256)
    architectures: list[str] = Field(min_length=1, max_length=32)
    configuration: ModelConfiguration

    @model_validator(mode="before")
    @classmethod
    def image_shape(cls, value):
        return normalize_runtime_image(value, "image_ref")

    @field_validator("image_ref")
    @classmethod
    def image_reference(cls, value):
        return runtime_image(value)


def profiles():
    raw = os.environ.get("HYPERMESH_MODEL_RUNTIME_PROFILES", "[]")
    try:
        if len(raw) > 64 * 1024:
            raise ValueError()
        values = json.loads(raw)
        if not isinstance(values, list) or len(values) > 32:
            raise ValueError()
        result = [RuntimeProfile.model_validate(value) for value in values]
        if len({profile.id for profile in result}) != len(result):
            raise ValueError()
        return result
    except (ValueError, ValidationError):
        raise HTTPException(
            503, "Reviewed private runtime profiles are unavailable"
        ) from None


def profile_by_id(profile_id):
    for profile in profiles():
        if profile.id == profile_id:
            return profile
    raise HTTPException(409, "Reviewed private runtime profile is unavailable")
