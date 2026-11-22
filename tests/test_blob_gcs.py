from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from google.oauth2 import service_account

from sentrel.blobs.gcs import GcsStore

NOW = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def credentials() -> service_account.Credentials:
    pem = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )
    return service_account.Credentials.from_service_account_info(
        {
            "type": "service_account",
            "client_email": "signer@sentrel-test.iam.gserviceaccount.com",
            "private_key": pem,
            "token_uri": "https://oauth2.googleapis.com/token",
            "project_id": "sentrel-test",
        }
    )


def _query(url: str) -> dict[str, list[str]]:
    return parse_qs(urlparse(url).query)


def test_gcs_upload_url_signs_type_and_length_range(
    credentials: service_account.Credentials,
) -> None:
    store = GcsStore("bkt", credentials=credentials)
    signed = store.sign_upload("t/a.png", "image/png", 1000, timedelta(minutes=5), NOW)
    assert signed.method == "PUT"
    assert signed.headers == {
        "Content-Type": "image/png",
        "x-goog-content-length-range": "1,1000",
    }
    assert signed.expires_at == NOW + timedelta(minutes=5)
    query = _query(signed.url)
    assert urlparse(signed.url).path == "/bkt/t/a.png"
    signed_headers = query["X-Goog-SignedHeaders"][0].split(";")
    assert "content-type" in signed_headers
    assert "x-goog-content-length-range" in signed_headers
    assert query["X-Goog-Expires"] == ["300"]


def test_gcs_download_url_expires_60(credentials: service_account.Credentials) -> None:
    store = GcsStore("bkt", credentials=credentials)
    url = store.sign_download("t/a.png", timedelta(seconds=60), NOW)
    assert _query(url)["X-Goog-Expires"] == ["60"]
    assert urlparse(url).path == "/bkt/t/a.png"


class _KeylessCredentials:
    service_account_email = "runtime@sentrel-test.iam.gserviceaccount.com"
    token = "ya29.fake"
    valid = True

    def refresh(self, request: object) -> None:
        raise AssertionError("a valid token must not be refreshed")


class _Blob:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def generate_signed_url(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return "https://signed.example/x"


class _Bucket:
    def __init__(self, blob: _Blob) -> None:
        self._blob = blob

    def blob(self, key: str) -> _Blob:
        return self._blob


class _Client:
    def __init__(self, blob: _Blob) -> None:
        self._blob = blob

    def bucket(self, name: str) -> _Bucket:
        return _Bucket(self._blob)


def test_gcs_keyless_uses_sign_blob() -> None:
    blob = _Blob()
    store = GcsStore("bkt", client=_Client(blob), credentials=_KeylessCredentials())  # type: ignore[arg-type]
    store.sign_upload("t/a.png", "image/png", 1000, timedelta(minutes=5), NOW)
    store.sign_download("t/a.png", timedelta(seconds=60), NOW)
    assert len(blob.calls) == 2
    for call in blob.calls:
        assert call["service_account_email"] == _KeylessCredentials.service_account_email
        assert call["access_token"] == "ya29.fake"
        assert call["version"] == "v4"


class _AuthorizedUserCredentials:
    """What ``gcloud auth application-default login`` yields: no signer, no service account."""

    token = "ya29.fake"
    valid = True


def test_gcs_credentials_that_cannot_sign_fail_at_construction() -> None:
    with pytest.raises(ValueError, match="service account key.*impersonation"):
        GcsStore("bkt", client=object(), credentials=_AuthorizedUserCredentials())
