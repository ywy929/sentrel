"""MQTT topic layout of the broker lane.

Identity comes from the topic, never from the payload: a gateway publishes only under
``sentrel/gw/{its own id}/up/``, and the device is the last level. Commands go the other way,
to ``sentrel/gw/{gateway id}/down/{device}``, published only by the commander.
"""

import re
from uuid import UUID

from sentrel.devices.models import EXTERNAL_ID_PATTERN

FORWARDER_USERNAME = "sentrel-forwarder"
FORWARDER_CLIENT_PREFIX = "sentrel-forwarder-"

COMMANDER_USERNAME = "sentrel-commander"
COMMANDER_CLIENT_PREFIX = "sentrel-commander-"

UPLINK_FILTER = "sentrel/gw/+/up/+"
DOWNLINK_FILTER = "sentrel/gw/+/down/+"
SHARED_UPLINK_FILTER = "$share/sentrel/" + UPLINK_FILTER

_EXTERNAL_ID = re.compile(EXTERNAL_ID_PATTERN)


def uplink_topic(gateway_id: UUID, external_id: str) -> str:
    return f"sentrel/gw/{gateway_id}/up/{external_id}"


def downlink_topic(gateway_id: UUID, external_id: str) -> str:
    return f"sentrel/gw/{gateway_id}/down/{external_id}"


def downlink_filter(gateway_id: UUID) -> str:
    """The filter a gateway subscribes to: every device's downlink under its own id."""
    return f"sentrel/gw/{gateway_id}/down/+"


def parse_uplink_topic(topic: str) -> tuple[UUID, str] | None:
    """``(gateway id, device external id)``, or ``None`` if ``topic`` is not an uplink topic."""
    return _parse_topic(topic, "up")


def parse_downlink_topic(topic: str) -> tuple[UUID, str] | None:
    """``(gateway id, device external id)``, or ``None`` if ``topic`` is not a downlink topic."""
    return _parse_topic(topic, "down")


def _parse_topic(topic: str, direction: str) -> tuple[UUID, str] | None:
    levels = topic.split("/")
    if len(levels) != 5 or levels[0] != "sentrel" or levels[1] != "gw" or levels[3] != direction:
        return None
    external_id = levels[4]
    if _EXTERNAL_ID.fullmatch(external_id) is None:
        return None
    try:
        gateway_id = UUID(levels[2])
    except ValueError:
        return None
    if str(gateway_id) != levels[2]:  # one spelling per gateway, the canonical one
        return None
    return gateway_id, external_id
