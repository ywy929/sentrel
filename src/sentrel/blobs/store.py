from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from sentrel.settings import Settings


@dataclass(frozen=True)
class SignedUpload:
    method: Literal["PUT", "POST"]
    url: str
    headers: dict[str, str]
    fields: dict[str, str]
    expires_at: datetime


class BlobStore(Protocol):
    def sign_upload(
        self, key: str, content_type: str, max_bytes: int, expires_in: timedelta, now: datetime
    ) -> SignedUpload: ...

    def sign_download(self, key: str, expires_in: timedelta, now: datetime) -> str: ...


def store_from_settings(settings: "Settings") -> BlobStore:
    if settings.blob_store == "local":
        from pathlib import Path

        from sentrel.blobs.local import LocalStore

        return LocalStore(
            Path(settings.blob_local_dir), settings.blob_signing_secret, settings.api_url
        )
    if not settings.blob_bucket:  # Settings validation guarantees it for non-local stores
        raise RuntimeError(f"blob_store {settings.blob_store!r} has no blob_bucket")
    if settings.blob_store == "s3":
        from sentrel.blobs.s3 import S3Store

        return S3Store(
            settings.blob_bucket,
            endpoint_url=settings.s3_endpoint_url,
            region=settings.s3_region,
        )
    from sentrel.blobs.gcs import GcsStore

    return GcsStore(settings.blob_bucket)
