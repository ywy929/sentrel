"""Payload decoders, looked up by the name a device type stores."""

from collections.abc import Mapping
from typing import Protocol


class Decoder(Protocol):
    def decode(self, payload: Mapping[str, object]) -> dict[str, object]: ...


class Passthrough:
    """The payload already is a mapping of channel key to value."""

    def decode(self, payload: Mapping[str, object]) -> dict[str, object]:
        return dict(payload)


DECODERS: Mapping[str, Decoder] = {"passthrough": Passthrough()}
