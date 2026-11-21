from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
from botocore.config import Config

from sentrel.blobs.store import SignedUpload


class S3Store:
    """S3 or any S3-compatible bucket. Credentials come from the standard AWS environment.

    Uploads are presigned POSTs whose policy pins the key, the content type and a 1..max_bytes
    length range. boto3 computes expiry from the real clock, so the injected ``now`` is
    ignored here and ``expires_at`` comes from the real clock too.
    """

    def __init__(
        self,
        bucket: str,
        *,
        endpoint_url: str | None,
        region: str,
        client: Any = None,
    ) -> None:
        self.bucket = bucket
        self._client = client or boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            region_name=region,
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
        )

    def sign_upload(
        self, key: str, content_type: str, max_bytes: int, expires_in: timedelta, now: datetime
    ) -> SignedUpload:
        expires_at = datetime.now(UTC) + expires_in
        post = self._client.generate_presigned_post(
            self.bucket,
            key,
            Fields={"Content-Type": content_type},
            Conditions=[
                ["content-length-range", 1, max_bytes],
                {"Content-Type": content_type},
                {"key": key},
            ],
            ExpiresIn=max(1, round(expires_in.total_seconds())),
        )
        return SignedUpload(
            method="POST", url=post["url"], headers={}, fields=post["fields"], expires_at=expires_at
        )

    def sign_download(self, key: str, expires_in: timedelta, now: datetime) -> str:
        url: str = self._client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": key},
            ExpiresIn=max(1, round(expires_in.total_seconds())),
        )
        return url
