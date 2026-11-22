from datetime import datetime, timedelta
from typing import Any

import google.auth
from google.auth.transport.requests import Request
from google.cloud import storage

from sentrel.blobs.store import SignedUpload


class GcsStore:
    """Google Cloud Storage with V4 signed URLs. Credentials come from ADC unless given.

    Key-bearing credentials sign locally. Keyless ones (a runtime service account) sign through
    IAM ``signBlob`` by passing ``service_account_email`` and ``access_token``.
    """

    def __init__(self, bucket: str, *, client: Any = None, credentials: Any = None) -> None:
        if credentials is None:
            credentials, project = google.auth.default()
            client = client or storage.Client(project=project, credentials=credentials)
        if not hasattr(credentials, "signer") and not hasattr(credentials, "service_account_email"):
            raise ValueError(
                "GCS credentials cannot sign URLs: they have neither a signer nor a service "
                "account email (authorized-user credentials from "
                "`gcloud auth application-default login` are like this). Use a service "
                "account key, or service account impersonation."
            )
        self.bucket = bucket
        self._credentials = credentials
        self._client = client or storage.Client(
            project=getattr(credentials, "project_id", None), credentials=credentials
        )

    def _signing_args(self) -> dict[str, Any]:
        credentials = self._credentials
        if hasattr(credentials, "signer"):
            return {"credentials": credentials}
        if not credentials.valid:
            credentials.refresh(Request())
        return {
            "service_account_email": credentials.service_account_email,
            "access_token": credentials.token,
        }

    def sign_upload(
        self, key: str, content_type: str, max_bytes: int, expires_in: timedelta, now: datetime
    ) -> SignedUpload:
        headers = {"x-goog-content-length-range": f"1,{max_bytes}"}
        url: str = (
            self._client.bucket(self.bucket)
            .blob(key)
            .generate_signed_url(
                version="v4",
                expiration=expires_in,
                method="PUT",
                content_type=content_type,
                headers=dict(headers),
                **self._signing_args(),
            )
        )
        return SignedUpload(
            method="PUT",
            url=url,
            headers={"Content-Type": content_type, **headers},
            fields={},
            expires_at=now + expires_in,
        )

    def sign_download(self, key: str, expires_in: timedelta, now: datetime) -> str:
        url: str = (
            self._client.bucket(self.bucket)
            .blob(key)
            .generate_signed_url(
                version="v4", expiration=expires_in, method="GET", **self._signing_args()
            )
        )
        return url
