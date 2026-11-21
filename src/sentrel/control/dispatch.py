"""Sending a command: what to send it to, and the senders for each transport.

A sender is called with no database transaction open. It returns the receiver's reference for
the command (or ``None``), or raises: the vendor error classes for a vendor send,
``BrokerSendError`` for a broker send, and ``SendConfigError`` when the server lacks what the
send needs. ``Senders`` is built once, in the app's lifespan, onto ``app.state.senders``.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

import httpx

from sentrel.devices.models import Transport
from sentrel.vendors import credentials
from sentrel.vendors.base import REGISTRY
from sentrel.vendors.http import VendorHttp

COMMAND_TIMEOUT_S = 30.0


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


@dataclass(frozen=True)
class Senders:
    """One sender per transport. ``broker`` is ``None`` until a broker sender is configured."""

    broker: CommandSender | None
    vendor: CommandSender
