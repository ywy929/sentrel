import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from sentrel.blobs.keys import mint_key
from sentrel.blobs.local import LocalStore
from sentrel.blobs.store import SignedUpload
from sentrel.main import create_app
from sentrel.settings import DEV_BLOB_SIGNING_SECRET, Settings

BASE = "http://blobs.test"
SECRET = "test-blob-secret-0123456789-abcdefghij"
JPEG = "image/jpeg"
MAX = 1024


def _settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)  # type: ignore[arg-type]


def _key() -> str:
    return mint_key(uuid.uuid4(), uuid.uuid4(), JPEG, datetime.now(UTC))


def _app(store: LocalStore, **overrides: object) -> FastAPI:
    app = create_app(_settings(**overrides))
    app.state.blob_store = store
    return app


@pytest.fixture
def store(tmp_path: Path) -> LocalStore:
    return LocalStore(tmp_path / "blobs", SECRET, BASE)


@pytest.fixture
async def client(store: LocalStore) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=_app(store), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _path(url: str) -> str:
    assert url.startswith(BASE)
    return url[len(BASE) :]


def _sign(
    store: LocalStore, key: str, *, now: datetime | None = None, max_bytes: int = MAX
) -> SignedUpload:
    return store.sign_upload(key, JPEG, max_bytes, timedelta(minutes=5), now or datetime.now(UTC))


async def test_local_upload_then_download(store: LocalStore, client: httpx.AsyncClient) -> None:
    key = _key()
    upload = _sign(store, key)
    assert upload.method == "PUT"
    assert upload.headers == {"Content-Type": JPEG}
    assert upload.fields == {}
    body = b"\xff\xd8\xff" + b"x" * 500

    put = await client.put(_path(upload.url), content=body, headers=upload.headers)
    assert put.status_code == 201
    assert (store.root / key).read_bytes() == body
    # no temp file left behind
    assert [p.name for p in (store.root / key).parent.iterdir()] == [Path(key).name]

    url = store.sign_download(key, timedelta(seconds=60), datetime.now(UTC))
    got = await client.get(_path(url))
    assert got.status_code == 200
    assert got.content == body


async def test_local_download_missing_is_404(store: LocalStore, client: httpx.AsyncClient) -> None:
    url = store.sign_download(_key(), timedelta(seconds=60), datetime.now(UTC))
    assert (await client.get(_path(url))).status_code == 404


async def test_local_refuses_wrong_type_oversize_expired_tampered(
    store: LocalStore, client: httpx.AsyncClient, tmp_path: Path
) -> None:
    key = _key()
    upload = _sign(store, key)
    path = _path(upload.url)

    wrong = await client.put(path, content=b"abc", headers={"Content-Type": "image/png"})
    assert wrong.status_code == 403

    big = await client.put(path, content=b"x" * (MAX + 1), headers=upload.headers)
    assert big.status_code == 413
    chunked = await client.put(path, content=_chunks(MAX + 1), headers=upload.headers)
    assert chunked.status_code == 413

    stale = _sign(store, key, now=datetime.now(UTC) - timedelta(minutes=10))
    expired = await client.put(_path(stale.url), content=b"abc", headers=stale.headers)
    assert expired.status_code == 403

    payload, _, sig = path.rpartition(".")
    flipped = "A" if sig[0] != "A" else "B"
    assert (
        await client.put(f"{payload}.{flipped}{sig[1:]}", content=b"a", headers=upload.headers)
    ).status_code == 403
    assert (await client.put(payload, content=b"a", headers=upload.headers)).status_code == 403

    # a download token cannot upload, and an upload token cannot download
    dl = store.sign_download(key, timedelta(seconds=60), datetime.now(UTC))
    assert (await client.put(_path(dl), content=b"a", headers=upload.headers)).status_code == 403
    assert (await client.get(path)).status_code == 403

    # nothing was written by any refusal, and no temp file survives
    assert not [p for p in store.root.rglob("*") if p.is_file()]


async def _chunks(total: int) -> AsyncIterator[bytes]:
    for _ in range(total // 100 + 1):
        yield b"x" * 100


async def test_local_refuses_overwrite(store: LocalStore, client: httpx.AsyncClient) -> None:
    key = _key()
    upload = _sign(store, key)
    path = _path(upload.url)
    assert (await client.put(path, content=b"first", headers=upload.headers)).status_code == 201
    second = await client.put(path, content=b"second", headers=upload.headers)
    assert second.status_code == 409
    assert (store.root / key).read_bytes() == b"first"
    assert [p.name for p in (store.root / key).parent.iterdir()] == [Path(key).name]


async def test_local_never_escapes_root(store: LocalStore, client: httpx.AsyncClient) -> None:
    upload = store.sign_upload(
        "t/x/../../../escape.jpg", JPEG, MAX, timedelta(minutes=5), datetime.now(UTC)
    )
    put = await client.put(_path(upload.url), content=b"a", headers=upload.headers)
    assert put.status_code == 403
    assert not (store.root.parent / "escape.jpg").exists()


async def test_local_routes_absent_when_store_not_local(store: LocalStore) -> None:
    app = _app(store, blob_store="s3", blob_bucket="bkt")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    upload = _sign(store, _key())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.put(_path(upload.url), content=b"a", headers=upload.headers)
        assert r.status_code == 404
    assert not [p for p in store.root.rglob("*") if p.is_file()]


async def test_local_routes_hidden_from_schema(
    store: LocalStore, client: httpx.AsyncClient
) -> None:
    paths = (await client.get("/api/v1/openapi.json")).json()["paths"]
    assert not [p for p in paths if "blobs" in p]


def test_settings_blob_defaults() -> None:
    s = _settings()
    assert (s.blob_store, s.blob_local_dir, s.blob_max_bytes, s.blob_bucket) == (
        "local",
        "var/blobs",
        10485760,
        None,
    )
    assert s.blob_signing_secret == DEV_BLOB_SIGNING_SECRET


def _prod(**overrides: str) -> Settings:
    values: dict[str, str] = {
        "env": "production",
        "jwt_secret": "j" * 40,
        "forwarder_secret": "f" * 40,
        "broker_auth_secret": "b" * 40,
        "scheduler_secret": "s" * 40,
        "commander_secret": "c" * 40,
        "blob_signing_secret": "l" * 40,
        "blob_store": "s3",
        "blob_bucket": "bkt",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def test_settings_blob_secret_must_differ() -> None:
    _prod()
    for other in ("forwarder_secret", "broker_auth_secret", "scheduler_secret", "commander_secret"):
        with pytest.raises(ValueError, match="must all differ"):
            _prod(blob_signing_secret=_prod().model_dump()[other])
    with pytest.raises(ValueError):
        _prod(blob_signing_secret="short")
    with pytest.raises(ValueError):
        _prod(blob_signing_secret=DEV_BLOB_SIGNING_SECRET)


def test_local_blob_store_refused_outside_local_and_test() -> None:
    with pytest.raises(ValidationError, match="blob_store"):
        _prod(blob_store="local", blob_bucket="")
    assert _settings(env="local", blob_store="local").blob_store == "local"
    assert _prod(env="test", blob_store="local").blob_store == "local"


@pytest.mark.parametrize("kind", ["s3", "gcs"])
def test_missing_bucket_fails_outside_local(kind: str) -> None:
    with pytest.raises(ValidationError, match="blob_bucket"):
        _settings(blob_store=kind)
    assert _settings(blob_store=kind, blob_bucket="b").blob_bucket == "b"
    assert _settings(blob_store="local").blob_bucket is None
