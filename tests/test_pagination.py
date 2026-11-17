import base64

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from tests.conftest import auth_headers
from tests.factories import make_tenant, make_user

URL = "/api/v1/tenants"


async def _admin_client(client: httpx.AsyncClient, tenants: int = 5) -> None:
    admin = await make_user("root@platform.example", platform_admin=True)
    client.headers.update(auth_headers(admin))
    for i in range(tenants):
        await make_tenant(f"tenant-{i}")


async def _walk(client: httpx.AsyncClient, limit: int) -> list[list[str]]:
    pages: list[list[str]] = []
    cursor: str | None = None
    while True:
        params: dict[str, str | int] = {"limit": limit}
        if cursor:
            params["cursor"] = cursor
        body = (await client.get(URL, params=params)).json()
        pages.append([item["slug"] for item in body["items"]])
        cursor = body["nextCursor"]
        if cursor is None:
            return pages


async def test_pages_cover_every_row_exactly_once(client: httpx.AsyncClient) -> None:
    await _admin_client(client)
    pages = await _walk(client, 2)
    assert [len(p) for p in pages] == [2, 2, 1]
    flat = [slug for page in pages for slug in page]
    assert sorted(flat) == [f"tenant-{i}" for i in range(5)]
    assert len(set(flat)) == 5


async def test_default_limit_is_50_and_max_is_200(client: httpx.AsyncClient) -> None:
    await _admin_client(client, tenants=3)
    assert (await client.get(URL)).json()["nextCursor"] is None
    ok = await client.get(URL, params={"limit": 200})
    assert ok.status_code == 200
    resp = await client.get(URL, params={"limit": 201})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "validation_error"


async def test_limit_zero_and_negative_are_422(client: httpx.AsyncClient) -> None:
    await _admin_client(client, tenants=1)
    for limit in ("0", "-1", "abc"):
        resp = await client.get(URL, params={"limit": limit})
        assert resp.status_code == 422
        assert resp.json()["error"]["code"] == "validation_error"


async def test_garbage_cursor_is_400_invalid_cursor(client: httpx.AsyncClient) -> None:
    await _admin_client(client, tenants=1)
    nonsense = base64.urlsafe_b64encode(b"nonsense").decode()
    bad_date = base64.urlsafe_b64encode(b"yesterday|00000000-0000-0000-0000-000000000000").decode()
    bad_uuid = base64.urlsafe_b64encode(b"2026-01-01T00:00:00+00:00|nope").decode()
    naive = base64.urlsafe_b64encode(
        b"2026-01-01T00:00:00|00000000-0000-0000-0000-000000000000"
    ).decode()
    zero = "00000000-0000-0000-0000-000000000000"
    too_early = base64.urlsafe_b64encode(f"0001-01-01T00:00:00+14:00|{zero}".encode()).decode()
    too_late = base64.urlsafe_b64encode(f"9999-12-31T23:59:59-14:00|{zero}".encode()).decode()
    for cursor in ("!!!", nonsense, bad_date, bad_uuid, naive, "é", too_early, too_late):
        resp = await client.get(URL, params={"cursor": cursor})
        assert resp.status_code == 400, cursor
        assert resp.json()["error"]["code"] == "invalid_cursor"


async def test_rows_with_identical_created_at_are_not_skipped(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    await _admin_client(client)
    await owner_conn.execute(
        text("update tenants set created_at = '2026-01-01 00:00:00.123456+00'")
    )
    pages = await _walk(client, 2)
    assert [len(p) for p in pages] == [2, 2, 1]
    assert len({slug for page in pages for slug in page}) == 5
