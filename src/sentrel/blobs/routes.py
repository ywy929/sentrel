"""Mint a short-lived URL a device uploads one blob through."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status
from pydantic import Field

from sentrel.blobs import ratelimit
from sentrel.blobs.keys import ALLOWED_TYPES, mint_key
from sentrel.db.session import tenant_session
from sentrel.devices.routes_devices import load_device
from sentrel.errors import TooManyRequests, UnsupportedMediaType, body_error
from sentrel.identity.deps import require
from sentrel.identity.principal import Principal
from sentrel.schemas import CamelModel
from sentrel.settings import Settings

router = APIRouter(tags=["blobs"])

WriteBlobs = Annotated[Principal, Depends(require("blobs:write"))]

UPLOAD_TTL = timedelta(minutes=5)


class UploadRequest(CamelModel):
    content_type: str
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
    "/devices/{device_id}/uploads", status_code=status.HTTP_201_CREATED, response_model=UploadOut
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
