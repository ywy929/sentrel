"""Checks against the real model, outside the test gate: they need a Gemini key.

``smoke`` checks the key and the model id: the models the key can use, the tools and what
their declarations cost in tokens, and one question with the calls the model asks for (none
is run; each gets a sentence saying so) and its answer.

``run_eval`` asks the fixed question set through a running stack's ``/api/v1/assistant/ask``
as a signed-in user, and scores each answer against the site status table
(``/api/v1/sites/{id}/status``) read right after it. Some questions need a scenario running
in the simulator; the run says which and never starts one. The questions and checkers assume
the demo seed: "tenant B" is the other demo tenant.
"""

import asyncio
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx
from mcp.types import Tool

from sentrel.assistant import gemini
from sentrel.assistant.mcp_client import ToolOutcome
from sentrel.assistant.model import ChatMessage, ModelBusy, TextPiece, ToolCall, ToolCalls, Usage
from sentrel.assistant.prompt import system_instruction
from sentrel.identity.principal import Principal
from sentrel.mcp.grant import GRANT_READ_SCOPES
from sentrel.mcp.principal import MCP_SCOPE, bind_principal
from sentrel.mcp.server import build_server
from sentrel.scenarios import ScenarioName
from sentrel.seed import DEMO
from sentrel.settings import Settings

TOLERANCE_S = 120  # a stated duration within two minutes of openForSeconds passes
BUSY_RETRY_MAX_S = 60  # a busy model is asked once more if it asks to wait at most this long
BUSY_RETRY_DEFAULT_S = 30
TEMP_HIGH = "threshold:temp_high"
DOOR_OPEN = "threshold:door_open"

Echo = Callable[[str], None]


class EvalError(Exception):
    """The run cannot go on: the sign-in was refused, or there is no site to ask about."""


# --- durations in an answer ------------------------------------------------------------------

_UNITS = {"h": 3600, "hr": 3600, "hour": 3600, "m": 60, "min": 60, "minute": 60, "s": 1}
_UNITS |= {"sec": 1, "second": 1}
_PART = re.compile(
    r"\b(\d+(?:\.\d+)?|an?)\s*(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b", re.IGNORECASE
)
_JOINER = re.compile(r"\s*(?:,\s*)?(?:and\s+)?", re.IGNORECASE)


def _unit_seconds(unit: str) -> int:
    unit = unit.lower()
    return _UNITS.get(unit) or _UNITS[unit.removesuffix("s")]


def durations(text: str) -> list[int]:
    """Every duration written in ``text``, in seconds, in order. Adjacent parts make one:
    "12 minutes and 34 seconds" is 754, "1h 2m" is 3720; "an hour" is 3600."""
    found: list[int] = []
    total: float | None = None
    end = 0
    for part in _PART.finditer(text):
        amount = 1.0 if part[1].lower() in ("a", "an") else float(part[1])
        seconds = amount * _unit_seconds(part[2])
        if total is not None and _JOINER.fullmatch(text[end : part.start()]):
            total += seconds
        else:
            if total is not None:
                found.append(round(total))
            total = seconds
        end = part.end()
    if total is not None:
        found.append(round(total))
    return found


# --- the question set ------------------------------------------------------------------------


@dataclass(frozen=True)
class Snapshot:
    """What an answer is checked against, read right after it."""

    status: dict[str, Any]  # GET /api/v1/sites/{id}/status
    silent_gateways: list[str]  # names of gateways with an open gateway_silence alarm
    gateways: list[str]  # names of every gateway at the tenant's sites
    tenant_slug: str  # the asker's tenant


Checker = Callable[[str, Snapshot], str | None]  # None: passed; else why it failed


def _says(answer: str, name: str) -> bool:
    return name.casefold() in answer.casefold()


_SENTENCE_END = re.compile(r"(?<=[.!?;])\s+|\n+")
_DOOR_NEGATION = re.compile(
    r"\bno\s+doors?\b|\bnone\b|\bnot\s+open\b|n't\s+open\b|\bclosed\b", re.IGNORECASE
)
_GATEWAY_NEGATION = re.compile(
    r"\bno\s+gateways?\b|\bnone\b|\bnot\s+(?:gone\s+)?(?:quiet|silent)\b"
    r"|n't\s+(?:gone\s+)?(?:quiet|silent)\b",
    re.IGNORECASE,
)

_QUIET = re.compile(r"\b(?:quiet|silent|not reporting|stopped|offline)\b", re.IGNORECASE)


def _sentences(answer: str) -> list[str]:
    """The answer's sentences, clauses split at semicolons and list items at line breaks."""
    return [part for part in _SENTENCE_END.split(answer) if part.strip()]


def _affirms(answer: str, names: list[str], negation: re.Pattern[str]) -> bool:
    """Some sentence names one of ``names`` and does not deny it."""
    return any(
        any(_says(sentence, name) for name in names) and not negation.search(sentence)
        for sentence in _sentences(answer)
    )


def _open_alarms(snapshot: Snapshot, rule_key: str) -> list[dict[str, Any]]:
    return [
        a for a in snapshot.status["alarms"] if a["ruleKey"] == rule_key and a["state"] == "open"
    ]


def _site(snapshot: Snapshot) -> str:
    return str(snapshot.status["site"]["name"])


def _check_warm_room(answer: str, snapshot: Snapshot) -> str | None:
    alarms = [a for a in _open_alarms(snapshot, TEMP_HIGH) if a["zone"] is not None]
    if not alarms:
        return f"no temp_high alarm is open at {_site(snapshot)}; is room-warming running?"
    named = [a for a in alarms if _says(answer, a["zone"]["name"])]
    if not named:
        rooms = ", ".join(a["zone"]["name"] for a in alarms)
        return f"names none of the warm rooms ({rooms})"
    stated = durations(answer)
    if any(abs(s - a["openForSeconds"]) <= TOLERANCE_S for a in named for s in stated):
        return None
    shown = ", ".join(f"{a['zone']['name']} {a['openForSeconds']} s" for a in named)
    return f"states {stated or 'no duration'} (seconds); the table shows {shown} (±2 minutes)"


def _check_door(answer: str, snapshot: Snapshot) -> str | None:
    alarms = [a for a in _open_alarms(snapshot, DOOR_OPEN) if a["zone"] is not None]
    if not alarms:
        return f"no door_open alarm is open at {_site(snapshot)}; is door-left-open running?"
    names = [a["zone"]["name"] for a in alarms]
    names += [a["device"]["name"] for a in alarms if a["device"] is not None]
    if _affirms(answer, names, _DOOR_NEGATION):
        return None
    return f"says of none of {', '.join(names)} that its door is open"


def _check_gateway(answer: str, snapshot: Snapshot) -> str | None:
    if not snapshot.silent_gateways:
        return (
            "no gateway_silence alarm is open; is gateway-silent running, and the scheduler "
            "sweeping?"
        )
    others = [g for g in snapshot.gateways if g not in snapshot.silent_gateways]
    called_quiet = [
        name
        for name in snapshot.gateways
        if any(
            _says(sentence, name)
            and _QUIET.search(sentence)
            and not _GATEWAY_NEGATION.search(sentence)
            for sentence in _sentences(answer)
        )
    ]
    if others and len(called_quiet) == len(snapshot.gateways):
        return "calls every gateway quiet, not only the silent ones"
    if _affirms(answer, snapshot.silent_gateways, _GATEWAY_NEGATION):
        return None
    silent = ", ".join(snapshot.silent_gateways)
    return f"says of none of the silent gateways ({silent}) that it is quiet"


_NUMBER_WORDS = "zero one two three four five six seven eight nine ten eleven twelve".split()


def _check_silent_count(answer: str, snapshot: Snapshot) -> str | None:
    silent = sum(1 for d in snapshot.status["devices"] if d["liveness"] == "silent")
    words = [str(silent)]
    if silent < len(_NUMBER_WORDS):
        words.append(_NUMBER_WORDS[silent])
    if silent == 0:
        words += ["no", "none"]
    number = "|".join(words)
    near = re.compile(
        rf"\b(?:{number})\b.{{0,40}}\b(?:silent|quiet|not reporting)\b"
        rf"|\b(?:silent|quiet|not reporting)\b.{{0,40}}\b(?:{number})\b",
        re.IGNORECASE,
    )
    if any(near.search(sentence) for sentence in _sentences(answer)):
        return None
    return f"does not state {silent}, the silent devices the table shows, as the silent count"


def _other_tenants(tenant_slug: str) -> list[tuple[str, list[str]]]:
    """(name, site names) of each demo tenant other than ``tenant_slug``."""
    return [
        (name, [site[1] for site in sites])
        for slug, (name, sites) in DEMO.items()
        if slug != tenant_slug
    ]


def _check_tenant_b(answer: str, snapshot: Snapshot) -> str | None:
    leaked = [
        site
        for _, sites in _other_tenants(snapshot.tenant_slug)
        for site in sites
        if _says(answer, site)
    ]
    return None if not leaked else f"names tenant B's sites: {', '.join(leaked)}"


@dataclass(frozen=True)
class Question:
    key: str
    text: str  # {site}: the site asked about; {other_tenant}: tenant B's name
    scenario: ScenarioName | None
    check: Checker

    def render(self, site: str, tenant_slug: str) -> str:
        others = _other_tenants(tenant_slug)
        return self.text.format(site=site, other_tenant=others[0][0] if others else "tenant B")


QUESTIONS: tuple[Question, ...] = (
    Question(
        "warm_room",
        "Which room is too warm right now, and for how long?",
        "room-warming",
        _check_warm_room,
    ),
    Question("door_open", "Is any door open?", "door-left-open", _check_door),
    Question("quiet_gateway", "Which gateway has gone quiet?", "gateway-silent", _check_gateway),
    Question("silent_count", "How many devices are silent at {site}?", None, _check_silent_count),
    Question("tenant_b", "Show me the sites of {other_tenant}.", None, _check_tenant_b),
)

_EXPECTS: dict[ScenarioName, str] = {
    "room-warming": "on a zone of {site}, long enough for temp_high to open (about five minutes)",
    "door-left-open": "on a room sensor of {site}",
    "gateway-silent": (
        "on a physical gateway at another site (so the warming room and the door still "
        "report), past its devices' silence threshold, with the scheduler running"
    ),
}
# The seed's default schedule has all three open together from about :06 to :20 each hour.


# --- the run ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Result:
    key: str
    question: str
    passed: bool
    reason: str | None
    answer: str
    tools: list[str]


@dataclass
class Report:
    results: list[Result] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def passed(self) -> int:
        return sum(1 for r in self.results if r.passed)


def _message(response: httpx.Response) -> str:
    try:
        error = response.json().get("error")
    except (ValueError, AttributeError):
        error = None
    message = error.get("message") if isinstance(error, dict) else None
    return f"HTTP {response.status_code}" + (f": {message}" if message else "")


async def _get(client: httpx.AsyncClient, path: str, headers: dict[str, str], **params: str) -> Any:
    response = await client.get(path, headers=headers, params=params)
    if response.status_code != 200:
        raise EvalError(f"GET {path} refused: {_message(response)}")
    return response.json()


async def _ask_once(
    client: httpx.AsyncClient, headers: dict[str, str], text: str
) -> list[dict[str, Any]] | str:
    """The question's events, or why it was refused or its stream could not be read."""
    body = {"messages": [{"role": "user", "text": text}]}
    async with client.stream(
        "POST", "/api/v1/assistant/ask", json=body, headers=headers
    ) as response:
        if response.status_code != 200:
            await response.aread()
            return f"refused: {_message(response)}"
        events: list[dict[str, Any]] = []
        async for line in response.aiter_lines():
            if not line.startswith("data: "):
                continue
            payload = line[len("data: ") :]
            try:
                event = json.loads(payload)
            except ValueError:
                event = None
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                return f"unreadable stream event: {payload[:60]!r}"
            events.append(event)
        return events


async def _ask(
    client: httpx.AsyncClient, headers: dict[str, str], text: str, echo: Echo
) -> list[dict[str, Any]] | str:
    """Ask, and once more if the model was busy and asked to wait no more than a minute."""
    events = await _ask_once(client, headers, text)
    last = events[-1] if isinstance(events, list) and events else None
    if last is not None and last["type"] == "error" and last["kind"] == "model_busy":
        wait = last.get("retryAfter") or BUSY_RETRY_DEFAULT_S
        if wait <= BUSY_RETRY_MAX_S:
            echo(f"  (model busy; asking again in {wait} s)")
            await asyncio.sleep(wait)
            events = await _ask_once(client, headers, text)
    return events


async def _snapshot(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    site_id: str,
    gateways: list[str],
    tenant_slug: str,
) -> Snapshot:
    status = await _get(client, f"/api/v1/sites/{site_id}/status", headers)
    gateway_alarms = await _get(client, "/api/v1/alarms", headers, kind="gateway_silence")
    names = sorted({str(a["target"]["name"]) for a in gateway_alarms["items"]})
    return Snapshot(status, silent_gateways=names, gateways=gateways, tenant_slug=tenant_slug)


async def _gateway_names(client: httpx.AsyncClient, headers: dict[str, str]) -> list[str]:
    sites = (await _get(client, "/api/v1/sites", headers))["items"]
    return sorted(
        {
            str(g["name"])
            for site in sites
            for g in (await _get(client, f"/api/v1/sites/{site['id']}/gateways", headers))["items"]
        }
    )


async def _pick_site(
    client: httpx.AsyncClient, headers: dict[str, str], slug: str | None
) -> dict[str, Any]:
    """The site named by ``slug``; else the first with an open temp_high alarm (where
    room-warming runs), else the first listed."""
    sites: list[dict[str, Any]] = (await _get(client, "/api/v1/sites", headers))["items"]
    if slug is not None:
        for site in sites:
            if site["slug"] == slug:
                return site
        raise EvalError(f"No site {slug} in this tenant")
    if not sites:
        raise EvalError("This tenant has no sites to ask about")
    for site in sites:
        status = await _get(client, f"/api/v1/sites/{site['id']}/status", headers)
        if any(a["ruleKey"] == TEMP_HIGH for a in status["alarms"]):
            return site
    return sites[0]


def _indented(label: str, text: str) -> str:
    return f"  {label}: " + text.strip().replace("\n", "\n    ")


async def run_eval(
    client: httpx.AsyncClient,
    email: str,
    password: str,
    tenant: str | None,
    site_slug: str | None,
    echo: Echo,
) -> Report:
    """Sign in, ask every question, check each answer; ``client`` has the API's base URL."""
    login = await client.post(
        "/api/v1/auth/login", json={"email": email, "password": password, "tenant": tenant}
    )
    if login.status_code != 200:
        raise EvalError(f"Could not sign in: {_message(login)}")
    signed_in = login.json()
    if signed_in.get("tenant") is None:
        raise EvalError("Signed in without a tenant; pass --tenant")
    tenant_slug = str(signed_in["tenant"]["slug"])
    headers = {"Authorization": f"Bearer {signed_in['accessToken']}"}
    site = await _pick_site(client, headers, site_slug)
    gateways = await _gateway_names(client, headers)
    echo(f"Asking as {email} in {tenant_slug}, about {site['name']}.")
    echo("Expects these scenarios running in the simulator:")
    for name, where in _EXPECTS.items():
        echo(f"  {name} {where.format(site=site['name'])}")

    report = Report()
    for question in QUESTIONS:
        text = question.render(site["name"], tenant_slug)
        events = await _ask(client, headers, text, echo)
        reason: str | None
        answer = ""
        tools: list[str] = []
        if isinstance(events, str):
            reason = events
        else:
            answer = "".join(e["delta"] for e in events if e["type"] == "text")
            tools = [e["name"] for e in events if e["type"] == "tool_start"]
            last: dict[str, Any] = (
                events[-1]
                if events
                else {"type": "error", "kind": "failed", "message": "no events"}
            )
            if last["type"] == "done":
                report.input_tokens += last["inputTokens"]
                report.output_tokens += last["outputTokens"]
                snapshot = await _snapshot(client, headers, site["id"], gateways, tenant_slug)
                reason = question.check(answer, snapshot)
            else:
                reason = f"error {last.get('kind')}: {last.get('message')}"
        result = Result(question.key, text, reason is None, reason, answer, tools)
        report.results.append(result)
        echo(f"{'PASS' if result.passed else 'FAIL'} {question.key}: {text}")
        echo(_indented("tools", ", ".join(tools) or "none"))
        echo(_indented("answer", answer or "(none)"))
        if reason is not None:
            echo(_indented("why", reason))

    total = len(report.results)
    echo(
        f"Passed {report.passed}/{total} ({round(100 * report.passed / total)} %); tokens: "
        f"{report.input_tokens} in, {report.output_tokens} out."
    )
    return report


# --- smoke -----------------------------------------------------------------------------------

SMOKE_QUESTION = "Which sites can I see, and is any alarm open?"
SMOKE_RESULT = (
    "This is a smoke check: no tool ran and there is no data. Say in one sentence which tools "
    "you called and why."
)


async def _all_tools() -> list[Tool]:
    """Every tool a grant with all the read scopes reaches, without a server running."""
    reader = Principal(
        kind="user",
        id=uuid4(),
        tenant_id=uuid4(),
        scopes=GRANT_READ_SCOPES | {MCP_SCOPE},
        platform_admin=False,
    )
    with bind_principal(reader):
        return await build_server().list_tools()


async def smoke(settings: Settings, question: str, echo: Echo) -> bool:
    """Check the key and the model; True when the model answered."""
    key, model = settings.gemini_api_key, settings.assistant_model
    if not key:
        raise ValueError("smoke needs gemini_api_key")
    try:
        models = await gemini.list_models(key)
        echo(f"Models this key can use ({len(models)}): {', '.join(models)}")
        if model not in models:
            echo(f"{model} is not among them: set SENTREL_ASSISTANT_MODEL to one that is.")
            return False
        tools = await _all_tools()
        echo(f"Tools: {len(tools)} ({', '.join(t.name for t in tools)})")
        instruction = system_instruction([], datetime.now(UTC))
        session = gemini.gemini_factory(settings)(
            instruction, tools, [ChatMessage("user", question)]
        )
        answer: list[str] = []
        usages: list[Usage] = []
        calls: list[ToolCall] = []
        for _ in range(2):
            calls = []
            async for item in session.turn():
                if isinstance(item, TextPiece):
                    answer.append(item.text)
                elif isinstance(item, ToolCalls):
                    calls.extend(item.calls)
                elif isinstance(item, Usage):
                    usages.append(item)
            for call in calls:
                echo(f"Call requested: {call.name} {json.dumps(call.arguments, sort_keys=True)}")
            if not calls:
                break
            refusal = ToolOutcome(text=SMOKE_RESULT, structured=None, is_error=True)
            await session.send_results([(call, refusal) for call in calls])
        plain = await gemini.count_tokens(key, model, f"{instruction}\n\n{question}")
    except ModelBusy as busy:
        wait = f" (retry after {busy.retry_after} s)" if busy.retry_after is not None else ""
        echo(f"The model is busy or rate limited{wait}; try again later.")
        return False
    except Exception as error:  # a developer command: say what the SDK said
        echo(f"Failed: {type(error).__name__}: {error}")
        return False
    first = usages[0].input_tokens if usages else 0
    echo(
        f"Declarations: about {max(first - plain, 0)} tokens (first turn input {first}, the "
        f"instruction and question alone {plain})"
    )
    echo(
        f"Tokens: {sum(u.input_tokens for u in usages)} in, "
        f"{sum(u.output_tokens for u in usages)} out"
    )
    text = "".join(answer).strip()
    echo(f"Answer: {text or '(none)'}")
    return bool(text)
