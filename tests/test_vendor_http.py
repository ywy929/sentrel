from collections.abc import Callable
from datetime import UTC, datetime

import httpx
import pytest

from sentrel.vendors.base import VendorAuthError, VendorPermanentError, VendorTransientError
from sentrel.vendors.http import VendorHttp

URL = "https://secret-host.example/v1/things?token=hunter2"
NOW = datetime(2026, 10, 21, 7, 28, 0, tzinfo=UTC)
Handler = Callable[[httpx.Request], httpx.Response]


def _make(handler: Handler) -> tuple[VendorHttp, list[float], list[int]]:
    sleeps: list[float] = []
    calls: list[int] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return handler(request)

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    client = httpx.AsyncClient(transport=httpx.MockTransport(wrapped))
    return VendorHttp(client, sleep=fake_sleep, clock=lambda: NOW), sleeps, calls


async def test_http_returns_json_and_passes_headers_params() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": [1]})

    http, sleeps, _ = _make(handler)
    out = await http.request("GET", URL, headers={"X-Key": "k"}, params={"a": "1"})
    assert out == {"ok": [1]}
    assert seen[0].headers["X-Key"] == "k"
    assert seen[0].url.params["a"] == "1"
    assert sleeps == []


@pytest.mark.parametrize(
    ("status", "headers", "exc", "retried"),
    [
        (401, {}, VendorAuthError, False),
        (403, {}, VendorAuthError, False),
        (404, {}, VendorPermanentError, False),
        (301, {"Location": "https://elsewhere.example/"}, VendorPermanentError, False),
        (304, {}, VendorPermanentError, False),
        (429, {}, VendorTransientError, True),
        (429, {"Retry-After": "3"}, VendorTransientError, True),
        (500, {}, VendorTransientError, True),
        (503, {}, VendorTransientError, True),
    ],
)
async def test_http_maps_status_codes(
    status: int, headers: dict[str, str], exc: type[Exception], retried: bool
) -> None:
    http, _, calls = _make(lambda r: httpx.Response(status, headers=headers, json={}))
    with pytest.raises(exc) as info:
        await http.request("GET", URL)
    assert type(info.value) is exc
    assert len(calls) == (3 if retried else 1)
    if status == 429 and headers:
        assert isinstance(info.value, VendorTransientError)
        assert info.value.retry_after == 3.0
    if isinstance(info.value, VendorPermanentError):
        assert info.value.status == status


async def test_http_200_ok() -> None:
    http, _, _ = _make(lambda r: httpx.Response(200, json={"a": 1}))
    assert await http.request("GET", URL) == {"a": 1}


async def test_http_retries_transient_then_succeeds() -> None:
    answers = iter([500, 503, 200])
    http, sleeps, calls = _make(lambda r: httpx.Response(next(answers), json={"v": 1}))
    assert await http.request("GET", URL) == {"v": 1}
    assert sleeps == [1.0, 2.0]
    assert len(calls) == 3


async def test_http_honours_retry_after_capped() -> None:
    answers = iter(
        [
            httpx.Response(429, headers={"Retry-After": "4"}),
            httpx.Response(429, headers={"Retry-After": "99"}),
            httpx.Response(200, json=[]),
        ]
    )
    http, sleeps, _ = _make(lambda r: next(answers))
    assert await http.request("GET", URL) == []
    assert sleeps == [4.0, 10.0]


async def test_http_retry_after_http_date_is_seconds_from_now() -> None:
    answers = iter(
        [
            httpx.Response(429, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:05 GMT"}),
            httpx.Response(429, headers={"Retry-After": "Wed, 21 Oct 2026 07:30:00 GMT"}),
            httpx.Response(200, json={}),
        ]
    )
    http, sleeps, _ = _make(lambda r: next(answers))
    assert await http.request("GET", URL) == {}
    assert sleeps == [5.0, 10.0]  # the second is two minutes away: capped


async def test_http_gives_up_on_the_final_attempt_without_waiting() -> None:
    http, sleeps, calls = _make(lambda r: httpx.Response(429, headers={"Retry-After": "99"}))
    with pytest.raises(VendorTransientError) as info:
        await http.request("GET", URL)
    assert len(calls) == 3
    assert sleeps == [10.0, 10.0]  # capped; nothing is slept after the last attempt
    assert info.value.retry_after == 99.0


async def test_http_ignores_unusable_retry_after() -> None:
    answers = iter(
        [
            httpx.Response(429, headers={"Retry-After": "Wed, 21 Oct 2026 07:27:00 GMT"}),
            httpx.Response(503, headers={"Retry-After": "soon"}),
            httpx.Response(200, json={}),
        ]
    )
    http, sleeps, _ = _make(lambda r: next(answers))
    await http.request("GET", URL)
    assert sleeps == [1.0, 2.0]


async def test_http_gives_up_after_two_retries() -> None:
    http, sleeps, calls = _make(lambda r: httpx.Response(500))
    with pytest.raises(VendorTransientError):
        await http.request("GET", URL)
    assert len(calls) == 3
    assert sleeps == [1.0, 2.0]


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ConnectError, httpx.ConnectTimeout])
async def test_http_timeout_and_connect_error_are_transient(error: type[httpx.HTTPError]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error("boom https://secret-host.example hunter2", request=request)

    http, sleeps, calls = _make(handler)
    with pytest.raises(VendorTransientError) as info:
        await http.request("GET", URL)
    assert len(calls) == 3
    assert sleeps == [1.0, 2.0]
    assert "hunter2" not in str(info.value)


@pytest.mark.parametrize("body", [b"", b"<html>nope</html>", b"{bad"])
async def test_http_non_json_is_permanent(body: bytes) -> None:
    http, sleeps, calls = _make(lambda r: httpx.Response(200, content=body))
    with pytest.raises(VendorPermanentError) as info:
        await http.request("GET", URL)
    assert type(info.value) is VendorPermanentError
    assert len(calls) == 1
    assert sleeps == []


@pytest.mark.parametrize(
    "error",
    [
        httpx.UnsupportedProtocol("ftp://secret-host.example hunter2"),
        httpx.DecodingError("bad gzip from secret-host.example hunter2"),
    ],
)
async def test_http_unsupported_protocol_and_decoding_error_are_permanent(
    error: httpx.HTTPError,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    http, sleeps, calls = _make(handler)
    with pytest.raises(VendorPermanentError) as info:
        await http.request("GET", URL)
    assert type(info.value) is VendorPermanentError
    assert len(calls) == 1 and sleeps == []
    assert info.value.__cause__ is None and info.value.__context__ is None


@pytest.mark.parametrize("status", [200, 401, 404, 429, 500])
async def test_http_error_message_has_no_url_or_secret(status: int) -> None:
    body = b"leaked hunter2 secret-host.example"
    http, _, _ = _make(lambda r: httpx.Response(status, content=body))
    with pytest.raises((VendorPermanentError, VendorTransientError)) as info:
        await http.request("GET", URL, headers={"Authorization": "Bearer hunter2"})
    text = str(info.value) + repr(info.value)
    for forbidden in ("hunter2", "secret-host", "example", "/v1/things", "leaked"):
        assert forbidden not in text
    assert info.value.__cause__ is None and info.value.__context__ is None


@pytest.mark.parametrize(
    "bad",
    [
        "https://secret-host.example:99999999/x\x00hunter2",
        "https://secret-host.example:abc/hunter2",
    ],
)
async def test_http_invalid_url_is_permanent_and_sanitised(bad: str) -> None:
    http, sleeps, calls = _make(lambda r: httpx.Response(200, json={}))
    with pytest.raises(VendorPermanentError) as info:
        await http.request("GET", bad)
    assert type(info.value) is VendorPermanentError
    assert str(info.value) == "vendor request could not be built"
    text = str(info.value) + repr(info.value)
    for forbidden in ("hunter2", "secret-host", "99999999"):
        assert forbidden not in text
    assert info.value.__cause__ is None and info.value.__context__ is None
    assert calls == [] and sleeps == []
