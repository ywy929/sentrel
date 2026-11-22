import base64
import binascii
import hashlib
import hmac
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, Response

from sentrel.blobs.keys import is_safe_key
from sentrel.blobs.store import SignedUpload
from sentrel.errors import AppError, Conflict, Forbidden, NotFound


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class LocalStore:
    """Development stand-in for a bucket: the API itself serves the signed-token routes."""

    def __init__(self, root: Path, secret: str, public_base_url: str) -> None:
        self.root = root
        self._secret = secret.encode()
        self._base = public_base_url.rstrip("/")

    def _token(self, claims: dict[str, Any]) -> str:
        payload = _b64(json.dumps(claims, separators=(",", ":"), sort_keys=True).encode())
        return f"{payload}.{_b64(self._mac(payload))}"

    def _mac(self, payload: str) -> bytes:
        return hmac.new(self._secret, payload.encode("ascii"), hashlib.sha256).digest()

    def verify(self, token: str, op: str, now: datetime) -> dict[str, Any]:
        """The token's claims, or ``Forbidden`` for any bad signature, op, key or expiry."""
        payload, dot, sig = token.partition(".")
        try:
            if not dot or not hmac.compare_digest(self._mac(payload), _unb64(sig)):
                raise Forbidden("Invalid upload token")
            claims = json.loads(_unb64(payload))
        except (ValueError, binascii.Error) as exc:
            raise Forbidden("Invalid upload token") from exc
        if (
            not isinstance(claims, dict)
            or claims.get("op") != op
            or not isinstance(claims.get("key"), str)
            or not is_safe_key(claims["key"])
            or not isinstance(claims.get("exp"), int)
        ):
            raise Forbidden("Invalid upload token")
        if now.timestamp() >= claims["exp"]:
            raise Forbidden("Token expired")
        return claims

    def path_for(self, key: str) -> Path:
        """``root/key``, never outside ``root``."""
        root = self.root.resolve()
        path = (root / key).resolve()
        if not is_safe_key(key) or not path.is_relative_to(root):
            raise Forbidden("Invalid upload token")
        return path

    def sign_upload(
        self, key: str, content_type: str, max_bytes: int, expires_in: timedelta, now: datetime
    ) -> SignedUpload:
        expires_at = now + expires_in
        token = self._token(
            {
                "key": key,
                "op": "put",
                "ct": content_type,
                "max": max_bytes,
                "exp": int(expires_at.timestamp()),
            }
        )
        return SignedUpload(
            method="PUT",
            url=f"{self._base}/blobs/{token}",
            headers={"Content-Type": content_type},
            fields={},
            expires_at=expires_at,
        )

    def sign_download(self, key: str, expires_in: timedelta, now: datetime) -> str:
        exp = int((now + expires_in).timestamp())
        return f"{self._base}/blobs/{self._token({'key': key, 'op': 'get', 'exp': exp})}"


def _store(request: Request) -> LocalStore:
    store = request.app.state.blob_store
    if not isinstance(store, LocalStore):
        raise RuntimeError("the local blob routes are mounted without a local store")
    return store


def _too_large() -> AppError:
    return AppError("payload_too_large", "Upload exceeds the size limit", 413)


router = APIRouter(include_in_schema=False)


@router.put("/blobs/{token}", status_code=201)
async def put_blob(token: str, request: Request) -> Response:
    store = _store(request)
    claims = store.verify(token, "put", datetime.now(UTC))
    if request.headers.get("content-type") != claims.get("ct"):
        raise Forbidden("Content-Type does not match the upload token")
    limit = claims.get("max")
    if not isinstance(limit, int):
        raise Forbidden("Invalid upload token")
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise _too_large()

    target = store.path_for(claims["key"])
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{uuid.uuid4().hex}.tmp"
    try:
        size = 0
        with tmp.open("xb") as out:
            async for chunk in request.stream():
                size += len(chunk)
                if size > limit:
                    raise _too_large()
                out.write(chunk)
        try:
            os.link(tmp, target)  # fails if the key exists, so two writers cannot both win
        except FileExistsError:
            raise Conflict("blob_exists", "An object already exists at this key") from None
    finally:
        tmp.unlink(missing_ok=True)
    return Response(status_code=201)


@router.get("/blobs/{token}")
async def get_blob(token: str, request: Request) -> FileResponse:
    store = _store(request)
    claims = store.verify(token, "get", datetime.now(UTC))
    path = store.path_for(claims["key"])
    if not path.is_file():
        raise NotFound()
    return FileResponse(path, headers={"X-Content-Type-Options": "nosniff"})
