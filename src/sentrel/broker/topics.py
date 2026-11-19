"""MQTT topic layout of the broker lane.

Identity comes from the topic, never from the payload: a gateway publishes only under
``sentrel/gw/{its own id}/up/``, and the device is the last level.
"""

import re
from uuid import UUID

from sentrel.devices.models import EXTERNAL_ID_PATTERN

FORWARDER_USERNAME = "sentrel-forwarder"
FORWARDER_CLIENT_PREFIX = "sentrel-forwarder-"

UPLINK_FILTER = "sentrel/gw/+/up/+"
SHARED_UPLINK_FILTER = "$share/sentrel/" + UPLINK_FILTER

_EXTERNAL_ID = re.compile(EXTERNAL_ID_PATTERN)


def uplink_topic(gateway_id: UUID, external_id: str) -> str:
    return f"sentrel/gw/{gateway_id}/up/{external_id}"


def parse_uplink_topic(topic: str) -> tuple[UUID, str] | None:
    """``(gateway id, device external id)``, or ``None`` if ``topic`` is not an uplink topic."""
    levels = topic.split("/")
    if len(levels) != 5 or levels[0] != "sentrel" or levels[1] != "gw" or levels[3] != "up":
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
