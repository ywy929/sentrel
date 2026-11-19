"""Request shapes shared by the REST lane and the passthrough decoder."""

from datetime import datetime
from typing import Any, Self

from pydantic import AwareDatetime, Field, field_validator, model_validator

from sentrel.schemas import CamelModel
from sentrel.telemetry.ingest import DropReason

MAX_READINGS_PER_REQUEST = 1000
MAX_KEY_LENGTH = 65
"""The longest channel key: two 32-character segments and a dot. Unknown keys are echoed
back under ``dropped``, so anything longer is refused rather than repeated."""


def _is_utf8_encodable(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


class DroppedOut(CamelModel):
    ts: datetime
    key: str | None
    reason: DropReason


class SampleIn(CamelModel):
    ts: AwareDatetime
    # Values are arbitrary JSON; coercion and dropping belong to the ingest service.
    readings: dict[str, Any] = Field(min_length=1, max_length=100)

    @field_validator("readings")
    @classmethod
    def _bounded_keys(cls, readings: dict[str, Any]) -> dict[str, Any]:
        # Checked here rather than on the key type, whose error would echo the key in `loc`.
        if any(len(key) > MAX_KEY_LENGTH for key in readings):
            raise ValueError(f"reading keys may be at most {MAX_KEY_LENGTH} characters")
        # A NUL or a lone surrogate cannot be stored or rendered back under `dropped`.
        if any("\x00" in key or not _is_utf8_encodable(key) for key in readings):
            raise ValueError("reading keys may not contain NUL or unpaired surrogates")
        return readings


class IngestBody(CamelModel):
    samples: list[SampleIn] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def _total_readings(self) -> Self:
        if sum(len(s.readings) for s in self.samples) > MAX_READINGS_PER_REQUEST:
            raise ValueError(f"at most {MAX_READINGS_PER_REQUEST} readings per request")
        return self
