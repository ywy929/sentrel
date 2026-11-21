import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import boto3
import httpx
import pytest
from testcontainers.community.minio import MinioContainer

from sentrel.blobs.s3 import S3Store
from sentrel.blobs.store import SignedUpload

BUCKET = "sentrel-test"
# Docker Hub's minio/minio images are gone; Chainguard still publishes a free image. Pinned by
# digest (resolved 2026-11-22 from :latest) so a moving tag cannot change what the test runs.
MINIO_IMAGE = (
    "cgr.dev/chainguard/minio"
    "@sha256:e9cf6b99c226e9539ed0f14b6f00e37b07da153c7ba1f4f8709c807574b471ec"
)
TTL = timedelta(minutes=5)


@pytest.fixture(scope="module")
def store() -> Iterator[S3Store]:
    with MinioContainer(MINIO_IMAGE) as minio:
        cfg = minio.get_config()
        endpoint = f"http://{cfg['endpoint']}"
        admin = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=cfg["access_key"],
            aws_secret_access_key=cfg["secret_key"],
            region_name="us-east-1",
        )
        admin.create_bucket(Bucket=BUCKET)
        yield S3Store(BUCKET, endpoint_url=endpoint, region="us-east-1", client=admin)


def _post(signed: SignedUpload, body: bytes, **override: str) -> httpx.Response:
    # The presigned fields come first and the file part last, as S3 requires.
    fields = {**signed.fields, **override}
    return httpx.post(signed.url, data=fields, files={"file": ("blob", body)})


def _sign(store: S3Store, key: str, max_bytes: int = 1000, ttl: timedelta = TTL) -> SignedUpload:
    return store.sign_upload(key, "image/png", max_bytes, ttl, datetime.now(UTC))


def test_s3_upload_then_download(store: S3Store) -> None:
    signed = _sign(store, "t/ok.png")
    assert signed.method == "POST"
    assert _post(signed, b"png-bytes").status_code == 204
    url = store.sign_download("t/ok.png", timedelta(seconds=60), datetime.now(UTC))
    got = httpx.get(url)
    assert got.status_code == 200
    assert got.content == b"png-bytes"


def test_s3_refuses_wrong_type(store: S3Store) -> None:
    signed = _sign(store, "t/type.png")
    assert _post(signed, b"x", **{"Content-Type": "text/html"}).status_code == 403


def test_s3_refuses_oversize(store: S3Store) -> None:
    signed = _sign(store, "t/big.png", max_bytes=10)
    assert _post(signed, b"x" * 11).status_code == 400


def test_s3_refuses_expired(store: S3Store) -> None:
    # boto3 presigns against the real clock, so let a 1-second policy lapse.
    signed = _sign(store, "t/late.png", ttl=timedelta(seconds=1))
    time.sleep(2.5)
    assert _post(signed, b"x").status_code == 403


def test_s3_refuses_different_key(store: S3Store) -> None:
    signed = _sign(store, "t/mine.png")
    assert _post(signed, b"x", key="t/other.png").status_code == 403
