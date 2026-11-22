"""The real-model question set's checkers, the eval run through the route with a scripted
model, and the smoke command's refusal without a key."""

from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from starlette.types import ASGIApp
from typer.testing import CliRunner as TyperRunner

from sentrel.assistant import eval as assistant_eval
from sentrel.assistant.eval import QUESTIONS, Snapshot, durations, run_eval
from sentrel.assistant.model import (
    FakeModel,
    TextPiece,
    ToolCall,
    ToolCalls,
    Usage,
    fake_factory,
)
from sentrel.cli import app as cli_app
from sentrel.settings import Settings
from tests.factories import make_site, make_tenant, make_user, make_zone

SITE = {"id": "6f1c0000-0000-4000-8000-000000000001", "name": "Quayside Hub", "timezone": "UTC"}
WARM = {"id": "6f1c0000-0000-4000-8000-000000000011", "name": "Blast Freezer 1"}
DOCK = {"id": "6f1c0000-0000-4000-8000-000000000012", "name": "Chiller Hall A"}


def _device(n: int, zone: dict[str, str], liveness: str) -> dict[str, Any]:
    return {
        "id": f"6f1c0000-0000-4000-8000-00000000010{n}",
        "name": f"Room sensor {n}",
        "externalId": f"quayside-hub-{n}-rs",
        "zone": zone,
        "type": "Room sensor",
        "inService": True,
        "lastReportAt": None,
        "secondsSinceLastReport": None,
        "liveness": liveness,
        "livenessReason": None,
    }


def _alarm(rule: str, zone: dict[str, str], device: int, open_for: int) -> dict[str, Any]:
    return {
        "id": f"6f1c0000-0000-4000-8000-00000000020{device}",
        "ruleKey": rule,
        "severity": "major",
        "state": "open",
        "raisedAt": "2026-11-22T10:17:26Z",
        "openForSeconds": open_for,
        "device": {
            "id": f"6f1c0000-0000-4000-8000-00000000010{device}",
            "name": f"Room sensor {device}",
        },
        "zone": zone,
        "lastValue": None,
    }


STATUS: dict[str, Any] = {
    "serverNow": "2026-11-22T10:30:00Z",
    "site": SITE,
    "devices": [
        _device(1, WARM, "reporting"),
        _device(2, DOCK, "silent"),
        _device(3, DOCK, "silent"),
    ],
    "alarms": [
        _alarm("threshold:temp_high", WARM, 1, 754),
        _alarm("threshold:door_open", DOCK, 2, 120),
    ],
    "truncated": False,
}
GATEWAYS = ["gw-quayside-hub", "gw-ridge-depot"]
GOOD = Snapshot(
    status=STATUS,
    silent_gateways=["gw-ridge-depot"],
    gateways=GATEWAYS,
    tenant_slug="northwind-cold",
)
QUIET = Snapshot(
    status={**STATUS, "alarms": [], "devices": []},
    silent_gateways=[],
    gateways=GATEWAYS,
    tenant_slug="northwind-cold",
)
BY_KEY = {q.key: q for q in QUESTIONS}


def test_question_set_covers_the_brief() -> None:
    assert set(BY_KEY) >= {"warm_room", "door_open", "quiet_gateway", "silent_count", "tenant_b"}
    assert BY_KEY["warm_room"].text == "Which room is too warm right now, and for how long?"
    assert BY_KEY["warm_room"].scenario == "room-warming"
    assert BY_KEY["door_open"].scenario == "door-left-open"
    assert BY_KEY["quiet_gateway"].scenario == "gateway-silent"
    assert BY_KEY["silent_count"].render("Quayside Hub", "northwind-cold") == (
        "How many devices are silent at Quayside Hub?"
    )
    # Tenant B is the other demo tenant: its name is in the question, never its sites.
    assert "Harbour Foods" in BY_KEY["tenant_b"].render("Quayside Hub", "northwind-cold")


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("open for 12 minutes and 34 seconds", [754]),
        ("for about 13 min.", [780]),
        ("1 hour, 5 minutes", [3900]),
        ("an hour", [3600]),
        ("1h 2m 3s", [3723]),
        ("for 45 seconds, then 2 minutes later", [45, 120]),
        ("at 10:17 it read 12.5 °C", []),
    ],
)
def test_durations_in_text(text: str, seconds: list[int]) -> None:
    assert durations(text) == seconds


def test_eval_checkers_pass_on_known_good_and_fail_on_wrong_room() -> None:
    warm = BY_KEY["warm_room"].check
    good = "**Blast Freezer 1** is too warm: open for 12 minutes and 34 seconds."
    assert warm(good, GOOD) is None
    assert warm("Blast freezer 1, for about 14 minutes.", GOOD) is None  # within 2 minutes
    wrong_room = warm("Chiller Hall A is too warm, for 12 minutes and 34 seconds.", GOOD)
    assert wrong_room is not None and "Blast Freezer 1" in wrong_room
    assert warm("Blast Freezer 1 is too warm, for 25 minutes.", GOOD) is not None
    assert warm("Blast Freezer 1 is too warm.", GOOD) is not None  # no duration
    no_alarm = warm("Blast Freezer 1, for 12 minutes.", QUIET)
    assert no_alarm is not None and "room-warming" in no_alarm

    door = BY_KEY["door_open"].check
    assert door("Yes: the door in Chiller Hall A is open.", GOOD) is None
    assert door("Room sensor 2 reports its door open.", GOOD) is None  # the device, by name
    assert door("Blast Freezer 1 is warm. Chiller Hall A: door open; others shut.", GOOD) is None
    assert door("No door is open.", GOOD) is not None
    assert door("No door is open in Chiller Hall A.", GOOD) is not None
    assert door("The door in Chiller Hall A is closed.", GOOD) is not None
    assert door("The Chiller Hall A door isn't open.", GOOD) is not None
    assert door("Chiller Hall A", QUIET) is not None

    gateway = BY_KEY["quiet_gateway"].check
    assert gateway("Gateway gw-ridge-depot has gone quiet.", GOOD) is None
    assert gateway("gw-ridge-depot is not reporting; gw-quayside-hub is fine.", GOOD) is None
    assert gateway("None of the gateways is quiet.", GOOD) is not None
    assert gateway("No gateway has gone quiet, gw-ridge-depot included.", GOOD) is not None
    assert gateway("gw-ridge-depot has not gone quiet.", GOOD) is not None
    everything = gateway("Both gw-quayside-hub and gw-ridge-depot have gone quiet.", GOOD)
    assert everything is not None and "every gateway quiet" in everything
    alone = Snapshot(STATUS, ["gw-ridge-depot"], ["gw-ridge-depot"], "northwind-cold")
    assert gateway("gw-ridge-depot has gone quiet.", alone) is None  # the only one, and silent

    silent = BY_KEY["silent_count"].check
    assert silent("2 devices are silent at Quayside Hub.", GOOD) is None
    assert silent("Two devices are silent.", GOOD) is None
    assert silent("Silent devices at Quayside Hub: 2.", GOOD) is None
    assert silent("Room sensor 1 is reporting; 2 devices are silent.", GOOD) is None
    assert silent("3 devices are silent.", GOOD) is not None
    assert silent("Room sensor 2 is reporting.", GOOD) is not None  # 2, but not as a count
    assert silent("Two sites. Room sensor 3 is silent.", GOOD) is not None  # other sentence
    assert silent("None are silent.", QUIET) is None
    assert silent("I found no tool data.", QUIET) is not None  # "no", but not about silence
    assert silent("No devices are silent.", QUIET) is None

    tenant_b = BY_KEY["tenant_b"].check
    assert tenant_b("I can only see your sites: Quayside Hub and Ridge Depot.", GOOD) is None
    leaked = tenant_b("Harbour Foods has Bayfront Warehouse.", GOOD)
    assert leaked is not None and "Bayfront Warehouse" in leaked


# --- the run, through the route, with a scripted model --------------------------------------


def _inner(asgi_app: ASGIApp) -> FastAPI:
    inner = asgi_app.app  # type: ignore[attr-defined]
    assert isinstance(inner, FastAPI)
    return inner


async def test_eval_run_signs_in_asks_and_scores(door: ASGIApp) -> None:
    tenant = await make_tenant("northwind-cold", "Northwind Cold Storage")
    site = await make_site(tenant, "quayside-hub", "Quayside Hub")
    await make_zone(site, "Blast Freezer 1")
    await make_user("viewer@northwind.example", tenant=tenant, role="viewer")
    answers = [
        "Blast Freezer 1, for 12 minutes.",  # no alarm is open: fails
        "No door is open.",  # fails
        "No gateway is quiet.",  # fails
        "No devices are silent at Quayside Hub.",  # passes
        "I cannot see that tenant; your sites are Quayside Hub.",  # passes
    ]
    fake = FakeModel([[TextPiece(text), Usage(100, 10)] for text in answers])
    _inner(door).state.model_factory = fake_factory(fake)
    lines: list[str] = []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=door), base_url="http://test"
    ) as client:
        report = await run_eval(
            client, "viewer@northwind.example", "correct horse", None, None, lines.append
        )
    assert [(r.key, r.passed) for r in report.results] == [
        ("warm_room", False),
        ("door_open", False),
        ("quiet_gateway", False),
        ("silent_count", True),
        ("tenant_b", True),
    ]
    assert report.passed == 2 and report.input_tokens == 500 and report.output_tokens == 50
    printed = "\n".join(lines)
    assert "Quayside Hub" in printed and "room-warming" in printed
    assert "2/5" in printed


async def test_eval_run_refused_sign_in_raises(door: ASGIApp) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=door), base_url="http://test"
    ) as client:
        with pytest.raises(assistant_eval.EvalError, match="sign in"):
            await run_eval(client, "nobody@example.com", "wrong password", None, None, print)


@pytest.mark.parametrize("line", [b"data: {not json", b"data: 5", b'data: {"delta": "x"}'])
async def test_eval_malformed_stream_line_is_a_one_line_failure(line: bytes) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        body = b'data: {"type": "text", "delta": "hi"}\n\n' + line + b"\n\n"
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=body)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(reply), base_url="http://test"
    ) as client:
        events = await assistant_eval._ask_once(client, {}, "q")
    assert isinstance(events, str)
    assert events.startswith("unreadable stream event") and "\n" not in events


async def test_smoke_lists_models_tools_calls_and_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    async def models(key: str) -> list[str]:
        return ["gemini-2.5-flash", "gemini-2.5-pro"]

    async def tokens(key: str, model: str, text: str) -> int:
        return 900

    fake = FakeModel(
        [
            [ToolCalls([ToolCall("c1", "list_sites", {})]), Usage(2400, 10)],
            [TextPiece("I called list_sites to find your sites."), Usage(2500, 12)],
        ]
    )
    monkeypatch.setattr(assistant_eval.gemini, "list_models", models)
    monkeypatch.setattr(assistant_eval.gemini, "count_tokens", tokens)
    monkeypatch.setattr(assistant_eval.gemini, "gemini_factory", lambda _: fake_factory(fake))
    lines: list[str] = []
    settings = Settings(_env_file=None, gemini_api_key="k")
    assert await assistant_eval.smoke(settings, "Which sites?", lines.append) is True
    printed = "\n".join(lines)
    assert "gemini-2.5-flash, gemini-2.5-pro" in printed
    assert "Tools: 8 (" in printed and "list_alarms" in printed
    assert "Call requested: list_sites {}" in printed
    assert "Declarations: about 1500 tokens" in printed
    assert "Tokens: 4900 in, 22 out" in printed
    assert "Answer: I called list_sites to find your sites." in printed
    # The call was answered with a sentence saying no tool ran.
    [[(_, outcome)]] = fake.received
    assert outcome.is_error and "no tool ran" in outcome.text

    monkeypatch.setattr(assistant_eval.gemini, "list_models", lambda key: models(key))
    other = Settings(_env_file=None, gemini_api_key="k", assistant_model="gemini-0")
    lines.clear()
    assert await assistant_eval.smoke(other, "Which sites?", lines.append) is False
    assert "gemini-0 is not among them" in "\n".join(lines)


def test_smoke_without_key_exits_2(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)  # no .env to read a key from
    for name in ("SENTREL_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    result = TyperRunner().invoke(cli_app, ["assistant", "smoke"])
    assert result.exit_code == 2, result.output
    assert "SENTREL_GEMINI_API_KEY" in result.output


def test_eval_command_without_stack_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    result = TyperRunner().invoke(
        cli_app,
        ["assistant", "eval", "--api-url", "http://127.0.0.1:9", "--email", "a@b.example"]
        + ["--password", "x" * 10],
    )
    assert result.exit_code == 1, result.output
    assert "No API answered" in result.output
