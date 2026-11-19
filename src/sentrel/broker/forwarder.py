"""The forwarder: the only broker subscriber.

For each uplink it builds a Pub/Sub-push-shaped envelope and POSTs it to the API's push route.
Delivery is bounded: a ``5xx`` or transport error is retried on a short ladder, then the
envelope goes to a dead-letter file. A ``4xx`` means misconfiguration and dead-letters at once.
Messages are auto-acknowledged, so a crash mid-retry loses that one message.
A refused subscription (a SUBACK reason code of 0x80 or more, such as not authorized after an
ACL regression) raises ``aiomqtt.MqttError``, which sends the run loop through its logged
reconnect-and-retry path rather than leaving a forwarder that is connected but deaf.
"""

import asyncio
import base64
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse
from uuid import uuid4

import aiomqtt
import httpx

from sentrel.broker.topics import (
    FORWARDER_CLIENT_PREFIX,
    FORWARDER_USERNAME,
    SHARED_UPLINK_FILTER,
    parse_uplink_topic,
)
from sentrel.settings import Settings

logger = logging.getLogger("sentrel.forwarder")

PUSH_PATH = "/internal/broker/push"
RETRY_DELAYS = (0.5, 1, 2, 4)
MAX_ATTEMPTS = len(RETRY_DELAYS) + 1
RECONNECT_DELAY_S = 5.0
REQUEST_TIMEOUT_S = 30.0
RADIO_PROPERTIES = ("rssi", "snr")

Outcome = Literal["delivered", "rejected", "exhausted"]


def build_envelope(
    *,
    topic: str,
    payload: bytes,
    received_at: datetime,
    user_properties: Mapping[str, str],
    message_id: str,
) -> dict[str, object] | None:
    """The push body for one uplink, or ``None`` when ``topic`` is not an uplink topic."""
    parsed = parse_uplink_topic(topic)
    if parsed is None:
        logger.warning("skipping message on unexpected topic %r", topic)
        return None
    gateway_id, external_id = parsed
    attributes = {
        "gatewayId": str(gateway_id),
        "externalId": external_id,
        "receivedAt": received_at.isoformat(),
    }
    for key in RADIO_PROPERTIES:
        if key in user_properties:
            attributes[key] = user_properties[key]
    return {
        "message": {
            "data": base64.b64encode(payload).decode("ascii"),
            "messageId": message_id,
            "attributes": attributes,
        },
    }


class Forwarder:
    def __init__(
        self,
        *,
        api_url: str,
        secret: str,
        client: httpx.AsyncClient,
        dead_letter: Path,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._url = api_url.rstrip("/") + PUSH_PATH
        self._headers = {"Authorization": f"Bearer {secret}"}
        self._client = client
        self._dead_letter = dead_letter
        self._sleep = sleep

    async def deliver(self, envelope: dict[str, object]) -> Outcome:
        error = ""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                response = await self._client.post(self._url, json=envelope, headers=self._headers)
            except Exception as exc:  # transport or unexpected; CancelledError still propagates
                error = f"transport error: {exc!r}"
            else:
                status = response.status_code
                if 200 <= status < 300:
                    return "delivered"
                error = f"HTTP {status}"
                if 400 <= status < 500:
                    logger.error("push rejected (%s); check the forwarder secret and API", error)
                    self._write_dead_letter(envelope, attempt, error)
                    return "rejected"
            if attempt < MAX_ATTEMPTS:
                logger.warning("push attempt %d failed (%s); retrying", attempt, error)
                await self._sleep(RETRY_DELAYS[attempt - 1])
        logger.error("push abandoned after %d attempts (%s)", MAX_ATTEMPTS, error)
        self._write_dead_letter(envelope, MAX_ATTEMPTS, error)
        return "exhausted"

    def _write_dead_letter(self, envelope: dict[str, object], attempts: int, error: str) -> None:
        record = {
            "at": datetime.now(UTC).isoformat(),
            "attempts": attempts,
            "error": error,
            "envelope": envelope,
        }
        try:
            self._dead_letter.parent.mkdir(parents=True, exist_ok=True)
            with self._dead_letter.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
        except OSError:
            # Last resort: keep the envelope recoverable from the log, never kill the process.
            logger.error("dead-letter write failed; record: %s", json.dumps(record), exc_info=True)


def _user_properties(message: aiomqtt.Message) -> dict[str, str]:
    pairs = getattr(message.properties, "UserProperty", None) or []
    return {str(k): str(v) for k, v in pairs}


SUBACK_FAILURE = 0x80


async def subscribe_uplinks(client: aiomqtt.Client) -> None:
    """Subscribe to the shared uplink filter; raise ``aiomqtt.MqttError`` if the broker refuses."""
    granted = await client.subscribe(SHARED_UPLINK_FILTER, qos=1)
    codes = [code if isinstance(code, int) else code.value for code in granted]
    if not codes or any(code >= SUBACK_FAILURE for code in codes):
        logger.error("subscription to %s refused (reason codes %s)", SHARED_UPLINK_FILTER, codes)
        raise aiomqtt.MqttError(f"subscription refused (reason codes {codes})")
    logger.info("subscribed to %s", SHARED_UPLINK_FILTER)


async def _consume(settings: Settings, forwarder: Forwarder) -> None:
    broker = urlparse(settings.broker_url)
    client = aiomqtt.Client(
        hostname=broker.hostname or "localhost",
        port=broker.port or 1883,
        identifier=FORWARDER_CLIENT_PREFIX + uuid4().hex[:8],
        username=FORWARDER_USERNAME,
        password=settings.forwarder_secret,
        protocol=aiomqtt.ProtocolVersion.V5,
    )
    async with client:
        await subscribe_uplinks(client)
        async for message in client.messages:
            payload = message.payload
            try:
                envelope = build_envelope(
                    topic=message.topic.value,
                    payload=bytes(payload) if isinstance(payload, bytes | bytearray) else b"",
                    received_at=datetime.now(UTC),
                    user_properties=_user_properties(message),
                    message_id=uuid4().hex,
                )
                if envelope is not None:
                    await forwarder.deliver(envelope)
            except Exception:  # one bad message must not drop the ones queued behind it
                logger.error("failed to forward message on %s", message.topic, exc_info=True)


async def run_forwarder(settings: Settings) -> None:
    """Subscribe and forward until cancelled; reconnect after 5 s when the broker link fails."""
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_S) as http:
        forwarder = Forwarder(
            api_url=settings.api_url,
            secret=settings.forwarder_secret,
            client=http,
            dead_letter=Path(settings.dead_letter_path),
        )
        while True:
            try:
                await _consume(settings, forwarder)
            except aiomqtt.MqttError as exc:
                logger.warning("broker connection lost (%s); reconnecting", exc)
            await asyncio.sleep(RECONNECT_DELAY_S)
