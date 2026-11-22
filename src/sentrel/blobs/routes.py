"""Mint a short-lived URL a device uploads one blob through."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status
from pydantic import Field
from sqlalchemy import select

from sentrel.blobs import ratelimit
from sentrel.blobs.keys import ALLOWED_TYPES, key_in_tenant, mint_key
from sentrel.db.session import tenant_session
from sentrel.devices.routes_devices import load_device
from sentrel.errors import AppError, NotFound, TooManyRequests, UnsupportedMediaType, body_error
from sentrel.events.models import Event
from sentrel.identity.deps import require
from sentrel.identity.principal import Principal
from sentrel.schemas import CamelModel, StorableText
from sentrel.settings import Settings

logger = logging.getLogger("sentrel.blobs")
router = APIRouter(tags=["blobs"])

WriteBlobs = Annotated[Principal, Depends(require("blobs:write"))]

ReadTelemetry = Annotated[Principal, Depends(require("telemetry:read"))]

UPLOAD_TTL = timedelta(minutes=5)
READ_TTL = timedelta(seconds=60)


class UploadRequest(CamelModel):
    content_type: StorableText
    size: Annotated[int | None, Field(ge=1)] = None


class UploadTarget(CamelModel):
    method: str
    url: str
    headers: dict[str, str]
    fields: dict[str, str]


class UploadOut(CamelModel):
    key: str
    upload: UploadTarget
    expires_at: datetime
    max_bytes: int


@router.post(
    "/devices/{device_id}/uploads",
    status_code=status.HTTP_201_CREATED,
    response_model=UploadOut,
    summary="Create a signed, short-lived upload URL for a device's image",
)
async def mint_upload(
    device_id: UUID, body: UploadRequest, principal: WriteBlobs, request: Request
) -> UploadOut:
    """Mint a key under the device's prefix and sign an upload for it. No blob row is written.

    The device lookup and the rate count share one short tenant transaction, which has ended
    before signing, so no transaction is open across the (rarely blocking) signing call.
    """
    assert principal.tenant_id is not None  # `require` refuses a tenantless caller
    settings: Settings = request.app.state.settings
    now = datetime.now(UTC)
    async with tenant_session(principal.tenant_id) as db:
        await load_device(db, device_id)
        if body.content_type not in ALLOWED_TYPES:
            raise UnsupportedMediaType(
                "unsupported_content_type",
                "Content type not allowed",
                {"allowed": sorted(ALLOWED_TYPES)},
            )
        if body.size is not None and body.size > settings.blob_max_bytes:
            raise body_error("size", f"Must be at most {settings.blob_max_bytes}")
        wait = await ratelimit.take(db, principal.tenant_id, device_id, now)
        if wait is not None:
            raise TooManyRequests("Too many upload URLs requested for this device", wait)

    max_bytes = body.size if body.size is not None else settings.blob_max_bytes
    key = mint_key(principal.tenant_id, device_id, body.content_type, now)
    signed = await asyncio.to_thread(
        request.app.state.blob_store.sign_upload,
        key,
        body.content_type,
        max_bytes,
        UPLOAD_TTL,
        now,
    )
    return UploadOut(
        key=key,
        upload=UploadTarget(
            method=signed.method, url=signed.url, headers=signed.headers, fields=signed.fields
        ),
        expires_at=signed.expires_at,
        max_bytes=max_bytes,
    )


class SnapshotOut(CamelModel):
    event_id: UUID
    ts: datetime
    key: str
    content_type: str | None = None
    size: int | None = None
    url: str
    expires_at: datetime


async def _sign_snapshot(request: Request, tenant_id: UUID, event: Event) -> SnapshotOut:
    """Sign a read URL for a loaded snapshot event; no transaction may be open here.

    Fails closed: a stored key outside the caller's tenant is a 404 and is never signed.
    """
    body = event.body
    key = body.get("key")
    if not isinstance(key, str) or not key_in_tenant(key, tenant_id):
        logger.warning(
            "snapshot event %s has a stored key outside its tenant; not signed", event.id
        )
        raise NotFound("Snapshot not found")
    content_type = body.get("contentType")
    size = body.get("size")
    now = datetime.now(UTC)
    url = await asyncio.to_thread(request.app.state.blob_store.sign_download, key, READ_TTL, now)
    return SnapshotOut(
        event_id=event.id,
        ts=event.ts,
        key=key,
        content_type=content_type if isinstance(content_type, str) else None,
        size=size if isinstance(size, int) and not isinstance(size, bool) else None,
        url=url,
        expires_at=now + READ_TTL,
    )


@router.get(
    "/devices/{device_id}/snapshot",
    response_model=SnapshotOut,
    summary="Read a device's latest snapshot as a short-lived download URL",
)
async def latest_snapshot(
    device_id: UUID, principal: ReadTelemetry, request: Request
) -> SnapshotOut:
    assert principal.tenant_id is not None  # `require` refuses a tenantless caller
    async with tenant_session(principal.tenant_id) as db:
        await load_device(db, device_id)
        event = (
            await db.scalars(
                select(Event)
                .where(
                    Event.tenant_id == principal.tenant_id,
                    Event.device_id == device_id,
                    Event.type == "snapshot",
                )
                .order_by(Event.ts.desc(), Event.id.desc())
                .limit(1)
            )
        ).one_or_none()
    if event is None:
        raise AppError("no_snapshot", "No snapshot for this device", 404)
    return await _sign_snapshot(request, principal.tenant_id, event)


@router.get(
    "/events/{event_id}/blob",
    response_model=SnapshotOut,
    summary="Read a snapshot event's image as a short-lived download URL",
)
async def event_blob(event_id: UUID, principal: ReadTelemetry, request: Request) -> SnapshotOut:
    assert principal.tenant_id is not None  # `require` refuses a tenantless caller
    async with tenant_session(principal.tenant_id) as db:
        event = (
            await db.scalars(
                select(Event).where(
                    Event.tenant_id == principal.tenant_id,
                    Event.id == event_id,
                    Event.type == "snapshot",
                )
            )
        ).one_or_none()
    if event is None:
        raise NotFound("Snapshot event not found")
    return await _sign_snapshot(request, principal.tenant_id, event)
