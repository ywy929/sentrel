"""Issuing a command to one device: create, send, record, never sending inside a transaction.

``issue_command`` runs three steps:

1. **Create**, in one tenant transaction: the checks, in this order, then the row as
   ``pending``, committed. The device is live (``NotFound``); the command and its parameters
   match the device type's declaration (``ValidationFailed``); the transport can carry
   commands (``Conflict("commands_unsupported")``); the site is not write-locked
   (``Conflict("site_write_locked")``, the site row read ``FOR SHARE``). A failed check
   raises before any row exists, so a malformed request keeps its 404 or 422 on a locked site.
2. **Send**, with no transaction open. The lock is first re-read in its own short
   transaction: a site locked (or removed) since the create rejects the command as
   ``write_locked`` and nothing is sent.
3. **Record**, in one short transaction, only while the row is still ``pending``: a command
   is recorded at most once, and one already rejected as ``abandoned`` stays so.

Every exception the send raises is recorded, as a fixed, sanitised message for its class.
A failure of the record itself propagates and leaves the row ``pending``.
"""

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy import and_, func, select, update

from sentrel.catalogue.models import DeviceType
from sentrel.control.dispatch import (
    BrokerSendError,
    IntegrationRef,
    SendConfigError,
    Senders,
    SendTarget,
)
from sentrel.control.models import Command, CommandStatus
from sentrel.control.spec import CommandInvalid, Commands, validate_command
from sentrel.control.write_lock import site_is_locked
from sentrel.db.session import tenant_session
from sentrel.devices.models import Gateway, Transport
from sentrel.devices.routes_devices import load_device
from sentrel.errors import Conflict, NotFound, body_error
from sentrel.hierarchy.models import Zone
from sentrel.vendors.base import (
    REGISTRY,
    VendorAuthError,
    VendorPermanentError,
    VendorTransientError,
)
from sentrel.vendors.models import VendorIntegration

logger = logging.getLogger("sentrel.control.commands")

ErrorClass = Literal[
    "write_locked", "transient", "permanent", "auth", "config", "abandoned", "unexpected"
]

# Fixed text only: never a URL, host, credential or exception text.
MESSAGES: dict[ErrorClass, str] = {
    "write_locked": "The site was write-locked, or removed, before the command was sent",
    "transient": "The receiver was unavailable; the command was not delivered",
    "permanent": "The receiver refused the command",
    "auth": "The vendor rejected the integration's credential",
    "config": "The command's transport is not configured on the server",
    "abandoned": "The command's outcome was never recorded",
    "unexpected": "The command failed unexpectedly",
}


@dataclass(frozen=True)
class UserIssuer:
    id: UUID


@dataclass(frozen=True)
class PrincipalIssuer:
    id: UUID


@dataclass(frozen=True)
class ScheduleIssuer:
    id: UUID


Issuer = UserIssuer | PrincipalIssuer | ScheduleIssuer


@dataclass(frozen=True)
class CommandRecord:
    id: UUID
    tenant_id: UUID
    device_id: UUID
    site_id: UUID
    name: str
    params: dict[str, Any]
    transport: Transport
    status: CommandStatus
    retryable: bool | None
    error: dict[str, Any] | None
    vendor_ref: str | None
    issued_by_user_id: UUID | None
    issued_by_principal_id: UUID | None
    schedule_id: UUID | None
    created_at: datetime
    finished_at: datetime | None


def _record_of(row: Command) -> CommandRecord:
    return CommandRecord(
        id=row.id,
        tenant_id=row.tenant_id,
        device_id=row.device_id,
        site_id=row.site_id,
        name=row.name,
        params=row.params,
        transport=row.transport,
        status=row.status,
        retryable=row.retryable,
        error=row.error,
        vendor_ref=row.vendor_ref,
        issued_by_user_id=row.issued_by_user_id,
        issued_by_principal_id=row.issued_by_principal_id,
        schedule_id=row.schedule_id,
        created_at=row.created_at,
        finished_at=row.finished_at,
    )


_specs: TypeAdapter[Commands] = TypeAdapter(Commands)


# ---- step 1: create --------------------------------------------------------------------


async def _create(
    tenant_id: UUID,
    device_id: UUID,
    name: str,
    params: Mapping[str, object],
    issuer: Issuer,
    now: datetime,
) -> tuple[SendTarget, UUID]:
    """What to send the new ``pending`` command to, and the device's site."""
    async with tenant_session(tenant_id) as db:
        device = await load_device(db, device_id)
        declared = await db.scalar(
            select(DeviceType.commands).where(DeviceType.id == device.device_type_id)
        )
        try:
            normalised = validate_command(_specs.validate_python(declared or []), name, params)
        except CommandInvalid as exc:
            raise body_error(exc.field, exc.message) from None
        gateway = (
            await db.execute(
                select(
                    Gateway.transport,
                    VendorIntegration.vendor,
                    VendorIntegration.base_url,
                    VendorIntegration.credential_ref,
                )
                .outerjoin(
                    VendorIntegration,
                    and_(
                        VendorIntegration.id == Gateway.integration_id,
                        VendorIntegration.deleted_at.is_(None),
                    ),
                )
                .where(Gateway.id == device.gateway_id)
            )
        ).one()
        integration = (
            IntegrationRef(gateway.vendor, gateway.base_url, gateway.credential_ref)
            if gateway.vendor is not None
            else None
        )
        if gateway.transport == "vendor_api" and integration is not None:
            # An adapter the server lacks is not judged here: the send records it as `config`.
            adapter = REGISTRY.get(integration.vendor)
            if adapter is not None and not adapter.capabilities().commands:
                raise Conflict("commands_unsupported", "The device's vendor does not take commands")
        site_id = await db.scalar(select(Zone.site_id).where(Zone.id == device.zone_id))
        if site_id is None:  # load_device found the zone live
            raise RuntimeError("a live device's zone has no site")
        locked = await site_is_locked(db, site_id, for_share=True)
        if locked is None:
            raise NotFound("Device not found")
        if locked:
            raise Conflict("site_write_locked", "The device's site is write-locked")
        command = Command(
            tenant_id=tenant_id,
            device_id=device.id,
            site_id=site_id,
            name=name,
            params=normalised,
            transport=gateway.transport,
            status="pending",
            issued_by_user_id=issuer.id if isinstance(issuer, UserIssuer) else None,
            issued_by_principal_id=issuer.id if isinstance(issuer, PrincipalIssuer) else None,
            schedule_id=issuer.id if isinstance(issuer, ScheduleIssuer) else None,
            created_at=now,
        )
        db.add(command)
        await db.flush()
    target = SendTarget(
        command_id=command.id,
        tenant_id=tenant_id,
        gateway_id=device.gateway_id,
        external_id=device.external_id,
        name=name,
        params=normalised,
        transport="broker" if gateway.transport == "broker" else "vendor_api",
        integration=integration,
    )
    return target, site_id


# ---- step 2: send ----------------------------------------------------------------------


@dataclass(frozen=True)
class _Outcome:
    status: Literal["dispatched", "rejected"]
    vendor_ref: str | None = None
    retryable: bool | None = None
    error: dict[str, Any] | None = None


def _rejected(
    error_class: ErrorClass,
    *,
    retryable: bool = False,
    status: int | None = None,
    retry_after: float | None = None,
) -> _Outcome:
    error: dict[str, Any] = {"class": error_class, "message": MESSAGES[error_class]}
    if status is not None:
        error["status"] = status
    if retry_after is not None:
        error["retryAfter"] = retry_after
    return _Outcome("rejected", retryable=retryable, error=error)


async def _send(tenant_id: UUID, site_id: UUID, target: SendTarget, senders: Senders) -> _Outcome:
    try:
        async with tenant_session(tenant_id) as db:
            locked = await site_is_locked(db, site_id, for_share=True)
        if locked is not False:  # locked, or the site is gone
            return _rejected("write_locked")
        sender = senders.broker if target.transport == "broker" else senders.vendor
        if sender is None:
            raise SendConfigError("no broker sender")
        ref = await sender.send(target)
    except VendorTransientError as exc:
        return _rejected("transient", retryable=True, retry_after=exc.retry_after)
    except VendorAuthError:
        return _rejected("auth")
    except VendorPermanentError as exc:
        return _rejected("permanent", status=exc.status)
    except SendConfigError:
        return _rejected("config")
    except BrokerSendError:
        return _rejected("transient", retryable=True)
    except Exception:
        logger.exception("command %s failed unexpectedly", target.command_id)
        return _rejected("unexpected")
    return _Outcome("dispatched", vendor_ref=ref)


# ---- step 3: record --------------------------------------------------------------------


async def _record(tenant_id: UUID, command_id: UUID, outcome: _Outcome) -> CommandRecord:
    async with tenant_session(tenant_id) as db:
        row = await db.scalar(
            update(Command)
            .where(Command.id == command_id, Command.status == "pending")
            .values(
                status=outcome.status,
                vendor_ref=outcome.vendor_ref,
                retryable=outcome.retryable,
                error=outcome.error,
                finished_at=func.now(),
            )
            .returning(Command)
        )
        if row is None:  # already recorded elsewhere: keep what is stored
            row = (await db.scalars(select(Command).where(Command.id == command_id))).one()
        return _record_of(row)


async def issue_command(
    tenant_id: UUID,
    device_id: UUID,
    name: str,
    params: Mapping[str, object],
    *,
    issuer: Issuer,
    senders: Senders,
    now: datetime,
    after_create: Callable[[], Awaitable[None]] | None = None,
) -> CommandRecord:
    """Create, send and record one command (see the module doc); the stored record.

    ``now`` is the command's ``created_at``; ``finished_at`` is the database's time at the
    record. ``after_create`` is for tests only: it runs after the create commits and before
    the lock is re-read.
    """
    target, site_id = await _create(tenant_id, device_id, name, params, issuer, now)
    if after_create is not None:
        await after_create()
    outcome = await _send(tenant_id, site_id, target, senders)
    if outcome.status == "rejected":
        logger.warning(
            "command %s rejected: %s", target.command_id, (outcome.error or {}).get("class")
        )
    return await _record(tenant_id, target.command_id, outcome)
