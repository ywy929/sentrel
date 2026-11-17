import asyncio
import threading
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx
import jwt
import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from sentrel.db.session import system_session
from sentrel.errors import BadRequest, Unauthenticated
from sentrel.identity import routes_auth
from sentrel.identity.models import User
from sentrel.identity.passwords import hash_password, validate_new_password, verify_password
from sentrel.identity.tokens import decode_access_token, issue_access_token
from sentrel.settings import Settings
from sentrel.tenancy.models import Tenant
from tests.factories import add_membership, make_tenant, make_user

LOGIN = "/api/v1/auth/login"


async def _login(client: httpx.AsyncClient, **body: Any) -> httpx.Response:
    return await client.post(LOGIN, json=body)


async def test_login_single_membership(client: httpx.AsyncClient, test_settings: Settings) -> None:
    acme = await make_tenant("acme")
    user = await make_user("admin@cold.example", tenant=acme)
    r = await _login(client, email="admin@cold.example", password="correct horse")
    assert r.status_code == 200
    body = r.json()
    assert body["tenant"] == {"id": str(acme.id), "slug": "acme"}
    assert body["expiresIn"] == 3600
    claims = decode_access_token(body["accessToken"], test_settings)
    assert claims.user_id == user.id
    assert claims.tenant_id == acme.id


async def test_login_wrong_password_and_unknown_email_look_identical(
    client: httpx.AsyncClient,
) -> None:
    await make_user("admin@cold.example", tenant=await make_tenant())
    wrong = await _login(client, email="admin@cold.example", password="not the password")
    unknown = await _login(client, email="nobody@cold.example", password="correct horse")
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()
    assert wrong.json()["error"]["code"] == "unauthenticated"


async def test_every_401_has_the_same_message(client: httpx.AsyncClient) -> None:
    await make_user("admin@cold.example", tenant=await make_tenant())
    login = await _login(client, email="admin@cold.example", password="bad password")
    assert login.status_code == 401
    assert login.json()["error"]["message"] == Unauthenticated().message


async def test_login_email_is_case_and_space_insensitive(client: httpx.AsyncClient) -> None:
    await make_user("admin@cold.example", tenant=await make_tenant())
    r = await _login(client, email=" Admin@Cold.example ", password="correct horse")
    assert r.status_code == 200


async def test_duplicate_email_differing_only_by_case_is_rejected() -> None:
    await make_user("admin@cold.example")
    with pytest.raises(IntegrityError):
        await make_user("Admin@Cold.example")


async def test_login_multiple_memberships_requires_tenant(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    borealis = await make_tenant("borealis")
    user = await make_user("admin@cold.example", tenant=borealis)
    await add_membership(user, acme)
    r = await _login(client, email="admin@cold.example", password="correct horse")
    assert r.status_code == 400
    error = r.json()["error"]
    assert error["code"] == "tenant_required"
    assert error["details"] == {"tenants": ["acme", "borealis"]}


async def test_login_with_tenant_slug_selects_it(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    borealis = await make_tenant("borealis")
    user = await make_user("admin@cold.example", tenant=acme)
    await add_membership(user, borealis)
    r = await _login(
        client, email="admin@cold.example", password="correct horse", tenant="borealis"
    )
    assert r.status_code == 200
    assert r.json()["tenant"] == {"id": str(borealis.id), "slug": "borealis"}


async def test_login_into_tenant_without_membership_is_401(client: httpx.AsyncClient) -> None:
    await make_user("admin@cold.example", tenant=await make_tenant("acme"))
    await make_tenant("borealis")
    r = await _login(
        client, email="admin@cold.example", password="correct horse", tenant="borealis"
    )
    assert r.status_code == 401


async def test_login_deleted_user_is_401(client: httpx.AsyncClient) -> None:
    user = await make_user("admin@cold.example", tenant=await make_tenant())
    async with system_session() as s:
        row = await s.get(User, user.id)
        assert row is not None
        row.deleted_at = datetime.now(UTC)
    r = await _login(client, email="admin@cold.example", password="correct horse")
    assert r.status_code == 401


async def test_login_into_deleted_tenant_is_401(client: httpx.AsyncClient) -> None:
    acme = await make_tenant("acme")
    await make_user("admin@cold.example", tenant=acme)
    async with system_session() as s:
        row = await s.get(Tenant, acme.id)
        assert row is not None
        row.deleted_at = datetime.now(UTC)
    by_default = await _login(client, email="admin@cold.example", password="correct horse")
    by_slug = await _login(
        client, email="admin@cold.example", password="correct horse", tenant="acme"
    )
    assert by_default.status_code == by_slug.status_code == 401


async def test_user_without_membership_and_not_admin_is_401(client: httpx.AsyncClient) -> None:
    await make_user("loner@cold.example")
    r = await _login(client, email="loner@cold.example", password="correct horse")
    assert r.status_code == 401


async def test_platform_admin_without_membership_gets_null_tenant(
    client: httpx.AsyncClient, test_settings: Settings
) -> None:
    await make_user("root@cold.example", platform_admin=True)
    r = await _login(client, email="root@cold.example", password="correct horse")
    assert r.status_code == 200
    assert r.json()["tenant"] is None
    assert decode_access_token(r.json()["accessToken"], test_settings).tenant_id is None


async def test_login_does_not_block_the_event_loop(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await make_user("admin@cold.example", tenant=await make_tenant())
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    original = routes_auth.verify_password

    def slow_verify(plain: str, hashed: str) -> bool:
        loop.call_soon_threadsafe(entered.set)
        release.wait(timeout=10)
        return original(plain, hashed)

    monkeypatch.setattr(routes_auth, "verify_password", slow_verify)
    login = asyncio.create_task(
        _login(client, email="admin@cold.example", password="correct horse")
    )
    await asyncio.wait_for(entered.wait(), timeout=10)
    # Verification is parked in a worker thread; the loop must still serve other requests.
    health = await client.get("/healthz")
    assert health.status_code == 200
    assert not login.done()
    release.set()
    assert (await login).status_code == 200


def test_decode_rejects_expired_tampered_and_wrong_secret_tokens(test_settings: Settings) -> None:
    uid = uuid4()
    token, _ = issue_access_token(user_id=uid, tenant_id=None, settings=test_settings)
    assert decode_access_token(token, test_settings).user_id == uid

    now = datetime.now(UTC)

    def forge(secret: str, **overrides: Any) -> str:
        payload: dict[str, Any] = {
            "sub": str(uid),
            "tid": None,
            "iat": now,
            "exp": now + timedelta(hours=1),
        }
        for key, value in overrides.items():
            if value is None:
                payload.pop(key, None)
            else:
                payload[key] = value
        return jwt.encode(payload, secret, algorithm="HS256")

    secret = test_settings.jwt_secret
    tampered = token[:-3] + ("AAA" if not token.endswith("AAA") else "BBB")
    bad = [
        forge(secret, exp=now - timedelta(seconds=5)),
        forge("another-secret-0123456789-0123456789-0123"),
        tampered,
        forge(secret, exp=None),
        forge(secret, iat=None),
        forge(secret, sub=None),
        forge(secret, sub="not-a-uuid"),
        forge(secret, tid="not-a-uuid"),
        "garbage",
    ]
    for candidate in bad:
        with pytest.raises(Unauthenticated):
            decode_access_token(candidate, test_settings)


def test_password_hash_is_argon2id_and_not_plaintext() -> None:
    hashed = hash_password("correct horse")
    assert hashed.startswith("$argon2id$")
    assert "correct horse" not in hashed
    assert verify_password("correct horse", hashed)
    assert not verify_password("wrong", hashed)
    assert not verify_password("anything", "not a hash")


def test_validate_new_password_enforces_minimum_length() -> None:
    validate_new_password("0123456789")
    with pytest.raises(BadRequest) as info:
        validate_new_password("short")
    assert info.value.code == "weak_password"


async def test_orm_update_then_reading_updated_at_works() -> None:
    tenant = await make_tenant("acme")
    async with system_session() as s:
        row = (await s.scalars(select(Tenant).where(Tenant.id == tenant.id))).one()
        before = row.updated_at
        row.name = "Renamed"
        await s.flush()
        assert row.updated_at >= before  # no lazy load (MissingGreenlet) after the UPDATE


async def test_login_rejects_oversized_password_without_hashing(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await make_user("admin@cold.example", tenant=await make_tenant())
    calls: list[str] = []
    monkeypatch.setattr(routes_auth, "verify_password", lambda p, h: calls.append(p) or False)
    r = await _login(client, email="admin@cold.example", password="x" * 1025)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "validation_error"
    assert calls == []
    ok = await _login(client, email="admin@cold.example", password="x" * 1024)
    assert ok.status_code == 401  # within the cap: verified (and wrong)
    assert len(calls) == 1


async def test_unknown_email_dummy_hash_is_computed_off_the_event_loop(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop_thread = threading.get_ident()
    threads: list[int] = []
    original = routes_auth.dummy_hash

    def recording_dummy_hash() -> str:
        threads.append(threading.get_ident())
        return original()

    monkeypatch.setattr(routes_auth, "dummy_hash", recording_dummy_hash)
    r = await _login(client, email="nobody@cold.example", password="correct horse")
    assert r.status_code == 401
    assert threads and all(t != loop_thread for t in threads)
