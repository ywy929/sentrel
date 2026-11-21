"""Sending a command: what to send it to, and the senders for each transport.

A sender is called with no database transaction open. It returns the receiver's reference for
the command (or ``None``), or raises: the vendor error classes for a vendor send,
``BrokerSendError`` for a broker send, and ``SendConfigError`` when the server lacks what the
send needs. ``Senders`` is built once, in the app's lifespan, onto ``app.state.senders``.
"""

import asyncio
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlparse
from uuid import UUID, uuid4

import aiomqtt
import httpx

from sentrel.broker.topics import COMMANDER_CLIENT_PREFIX, COMMANDER_USERNAME, downlink_topic
from sentrel.devices.models import Transport
from sentrel.vendors import credentials
from sentrel.vendors.base import REGISTRY
from sentrel.vendors.http import VendorHttp

COMMAND_TIMEOUT_S = 30.0
PUBACK_FAILURE = 0x80  # MQTT 5: reason codes from 0x80 refuse the publish

logger = logging.getLogger("sentrel.control.dispatch")


class BrokerSendError(Exception):
    """The broker did not accept the publish."""


class SendConfigError(Exception):
    """The server lacks what the send needs: a secret, an adapter, a sender."""


@dataclass(frozen=True)
class IntegrationRef:
    vendor: str
    base_url: str
    credential_ref: str | None


@dataclass(frozen=True)
class SendTarget:
    command_id: UUID
    tenant_id: UUID
    gateway_id: UUID
    external_id: str
    name: str
    params: Mapping[str, object]
    transport: Transport
    integration: IntegrationRef | None


class CommandSender(Protocol):
    async def send(self, target: SendTarget) -> str | None: ...


def command_http(client: httpx.AsyncClient) -> VendorHttp:
    """The vendor HTTP helper for commands: never retried, since a retry could run it twice."""
    return VendorHttp(client, max_retries=0)


class VendorSender:
    """Sends through the gateway's vendor adapter."""

    def __init__(self, http: VendorHttp) -> None:
        self.http = http

    async def send(self, target: SendTarget) -> str | None:
        integration = target.integration
        if integration is None:
            raise SendConfigError("no integration")
        adapter_cls = REGISTRY.get(integration.vendor)
        ref = integration.credential_ref
        secret = credentials.resolve(ref) if ref is not None else None
        if adapter_cls is None or secret is None:
            raise SendConfigError("vendor or secret not configured")
        adapter = adapter_cls(self.http, integration.base_url, secret)
        return await adapter.send_command(target.external_id, target.name, target.params)


class BrokerSender:
    """Publishes the command to the device's downlink topic as the broker's commander.

    One short connection per command: connect, publish at QoS 1, wait for the PUBACK,
    disconnect. The send is accepted only when the PUBACK reason code is a success: EMQX
    acknowledges an ACL-refused publish with a failure code, which aiomqtt does not surface.
    Once that PUBACK is in, a failing or stalled disconnect is logged, not raised: the command
    was accepted. The returned vendor reference is always ``None``.
    """

    def __init__(self, broker_url: str, secret: str, *, connect_timeout_s: float = 5.0) -> None:
        self.broker = urlparse(broker_url)
        self.secret = secret
        self.connect_timeout_s = connect_timeout_s

    async def send(self, target: SendTarget) -> str | None:
        payload = json.dumps(
            {"commandId": str(target.command_id), "name": target.name, "params": target.params}
        ).encode("utf-8")
        client = aiomqtt.Client(
            hostname=self.broker.hostname or "localhost",
            port=self.broker.port or 1883,
            identifier=COMMANDER_CLIENT_PREFIX + uuid4().hex,
            username=COMMANDER_USERNAME,
            password=self.secret,
            protocol=aiomqtt.ProtocolVersion.V5,
            timeout=self.connect_timeout_s,
        )
        acknowledged: list[int] = []  # PUBACK reason codes; this client sends one message
        paho = client._client
        on_publish = paho.on_publish

        def record(*args: Any) -> None:  # (client, userdata, mid, reason_code, properties)
            code = args[3]
            acknowledged.append(code if isinstance(code, int) else code.value)
            if on_publish is not None:
                on_publish(*args)

        paho.on_publish = record
        try:
            try:
                async with asyncio.timeout(self.connect_timeout_s * 2):
                    await client.__aenter__()
                    await client.publish(
                        downlink_topic(target.gateway_id, target.external_id),
                        payload,
                        qos=1,
                        timeout=self.connect_timeout_s,
                    )
            except (aiomqtt.MqttError, TimeoutError, OSError) as exc:
                raise BrokerSendError("broker publish failed") from exc
            if not acknowledged or any(code >= PUBACK_FAILURE for code in acknowledged):
                raise BrokerSendError("broker refused the publish")
        finally:
            await self._disconnect(client)
        return None

    async def _disconnect(self, client: aiomqtt.Client) -> None:
        try:
            await asyncio.wait_for(client.__aexit__(None, None, None), self.connect_timeout_s)
        except Exception:  # noqa: BLE001 - the send's outcome is already decided
            logger.warning("broker disconnect after a command failed", exc_info=True)


@dataclass(frozen=True)
class Senders:
    """One sender per transport. ``broker`` is ``None`` only where no broker sender was built."""

    broker: CommandSender | None
    vendor: CommandSender
