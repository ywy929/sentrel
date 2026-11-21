"""Registered event types: a body shape a type must have, checked before anything is stored.

An unregistered type is stored with any JSON object body. Only ``snapshot`` is registered.
"""

from collections.abc import Mapping
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, ValidationError

from sentrel.blobs.keys import device_prefix, is_safe_key


class EventInvalid(Exception):
    """An event that breaks a rule. ``field`` is the path inside the event, e.g. ``body.key``."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field
        self.message = message


class SnapshotBody(BaseModel):
    """A reference to an uploaded image. Extra fields are allowed."""

    model_config = ConfigDict(extra="allow")

    key: StrictStr
    content_type: StrictStr | None = Field(default=None, alias="contentType")
    size: StrictInt | None = Field(default=None, ge=0)


REGISTERED: Mapping[str, type[BaseModel]] = {"snapshot": SnapshotBody}


def validate_registered(
    type_: str, body: dict[str, object], *, tenant_id: UUID, device_id: UUID
) -> None:
    """Raise ``EventInvalid`` (field relative to the body) if a registered type's body is wrong.

    The snapshot key must lie under the event's own tenant and device prefix, and be safe.
    Messages are fixed and never echo the body.
    """
    model = REGISTERED.get(type_)
    if model is None:
        return
    try:
        parsed = model.model_validate(body)
    except ValidationError as exc:
        first = exc.errors()[0]
        field = ".".join(str(part) for part in first["loc"]) or "body"
        raise EventInvalid(field, "Invalid value") from None
    if isinstance(parsed, SnapshotBody):
        key = parsed.key
        if not is_safe_key(key) or not key.startswith(device_prefix(tenant_id, device_id)):
            raise EventInvalid("key", "Must be a key under this device's own prefix")
