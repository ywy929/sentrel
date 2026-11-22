"""Request-body validation, driven from the OpenAPI document so new routes are swept too.

Postgres text holds no NUL and only valid UTF-8, yet a JSON string can carry a NUL escape or
an unpaired surrogate escape. Every string field of every JSON create/update body must turn
those into a 422 ``validation_error``, never a 500, and must still accept ordinary text in
any script.
"""

import copy
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from starlette.types import ASGIApp

from sentrel.control.dispatch import Senders, SendTarget
from sentrel.identity.principal import SERVICE_SCOPES
from sentrel.schemas import DESCRIPTION_MAX_LENGTH
from sentrel.vendors.base import REGISTRY
from tests.conftest import auth_headers
from tests.factories import make_service_key, make_tenant, make_user

API = "/api/v1"
PROBE = "@@probe@@"  # swapped for a raw JSON escape in the encoded body
BAD_VALUES = {"nul": '"\\u0000x"', "surrogate": '"\\ud800"'}
# Accents, emoji, CJK, right-to-left (Hebrew and Arabic).
INTERNATIONAL = "Café 冷蔵庫 🧊 שלום مرحبا"
TS = "2030-01-01T00:00:00Z"
SOON = (datetime.now(UTC) + timedelta(days=1)).isoformat()  # shelving is capped at 7 days

_ID = str(uuid.uuid4())
_DEVICE_TYPE = {
    "name": "Probe sensor",
    "channels": [{"key": "temp", "dataType": "number", "unit": "C"}],
    "alarmRules": [{"key": "hot", "condition": "temp > 30", "severity": "warning"}],
    "commands": [
        {
            "name": "set_target",
            "description": "Set the target",
            "params": [{"key": "value", "dataType": "number"}],
        }
    ],
}
_INTEGRATION = {"vendor": sorted(REGISTRY)[0], "name": "Cloud", "baseUrl": "https://vendor.example"}

# "METHOD path-template" -> a body that is valid on its own. Path ids are random UUIDs, so a
# valid body ends in 404/409 at worst: validation runs before the lookup.
BASELINES: dict[str, dict[str, Any]] = {
    "POST /alarms/{alarm_id}/acknowledge": {"note": "seen"},
    "POST /alarms/{alarm_id}/clear": {"note": "done"},
    "POST /alarms/{alarm_id}/shelve": {"until": SOON, "notes": "later"},
    "POST /alarms/{alarm_id}/unshelve": {"note": "back"},
    "POST /assistant/ask": {"messages": [{"role": "user", "text": "hello"}]},
    "POST /auth/login": {"email": "someone@example.test", "password": "correct horse"},
    "POST /control-profiles": {
        "name": "Night",
        "deviceTypeId": _ID,
        "steps": [{"at": "06:00", "command": "set_target", "params": {}}],
    },
    "PATCH /control-profiles/{profile_id}": {
        "name": "Night",
        "steps": [{"at": "06:00", "command": "set_target", "params": {}}],
    },
    "POST /device-types": _DEVICE_TYPE,
    "PATCH /device-types/{device_type_id}": {**_DEVICE_TYPE, "description": "d"},
    "POST /devices": {"zoneId": _ID, "deviceTypeId": _ID, "externalId": "dev-1", "name": "Probe"},
    "PATCH /devices/{device_id}": {"name": "Probe"},
    "POST /devices/{device_id}/commands": {"name": "set_target", "params": {}},
    "POST /devices/{device_id}/events": {"events": [{"type": "door.open", "ts": TS, "body": {}}]},
    "POST /devices/{device_id}/telemetry": {"samples": [{"ts": TS, "readings": {"temp": 1}}]},
    "POST /devices/{device_id}/uploads": {"contentType": "image/png"},
    "PATCH /gateways/{gateway_id}": {"name": "Gateway"},
    "POST /integrations": _INTEGRATION,
    "PATCH /integrations/{integration_id}": {"name": "Cloud", "baseUrl": "https://vendor.example"},
    "POST /members": {
        "email": "new@example.test",
        "role": "viewer",
        "displayName": "New",
        "password": "a long enough password",
    },
    "PATCH /members/{member_id}": {"role": "viewer"},
    "POST /service-principals": {"name": "ingest", "scopes": ["hierarchy:read"]},
    "POST /sites": {"slug": "depot-north", "name": "Depot", "timezone": "Asia/Kuala_Lumpur"},
    "PATCH /sites/{site_id}": {"name": "Depot", "timezone": "Europe/Oslo"},
    "POST /sites/{site_id}/gateways": {"kind": "physical", "name": "Gateway"},
    "PUT /sites/{site_id}/write-lock": {"locked": True},
    "POST /sites/{site_id}/zones": {"name": "Zone"},
    "PATCH /zones/{zone_id}": {"name": "Zone"},
    "POST /tenants": {"slug": "borealis", "name": "Borealis"},
    "PATCH /tenants/{tenant_id}": {"name": "Borealis"},
    "POST /zone-schedules": {"zoneId": _ID, "profileId": _ID},
    "PATCH /zone-schedules/{schedule_id}": {"profileId": _ID},
}

# Operations left out of the sweep, and why. Keep it short.
SKIPS: dict[str, str] = {}

# Ingest routes take a service key, not a user token.
KEY_ROUTES = {
    "POST /devices/{device_id}/events",
    "POST /devices/{device_id}/telemetry",
    "POST /devices/{device_id}/uploads",
}

# The positive sweep skips these: a valid body would start a real model call.
NO_POSITIVE_SWEEP = {"POST /assistant/ask"}

# Field names that hold free text. Everything else has its own grammar (slugs, emails, keys,
# external ids, time zones, passwords, expressions, content types) and is left to the negative
# sweep alone.
FREE_TEXT_FIELDS = {"name", "description", "notes", "note", "displayName", "unit", "hardwareId"}
# ... and a command spec's ``name`` is a key, not a label.
NOT_FREE_TEXT = {("commands", "*", "name")}


def _resolve(schema: dict[str, Any], doc: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in schema:
        node: Any = doc
        for part in schema["$ref"].removeprefix("#/").split("/"):
            node = node[part]
        schema = node
    return schema


def string_leaves(
    schema: dict[str, Any], doc: dict[str, Any], path: tuple[str, ...] = ()
) -> list[tuple[tuple[str, ...], int | None]]:
    """Every string-typed leaf under ``schema``: ``(path, max_length)``; ``*`` is an array item."""
    schema = _resolve(schema, doc)
    if "anyOf" in schema or "oneOf" in schema:
        out: list[tuple[tuple[str, ...], int | None]] = []
        for branch in schema.get("anyOf", []) + schema.get("oneOf", []):
            out += string_leaves(branch, doc, path)
        return out
    if schema.get("type") == "string":
        if "enum" in schema or "format" in schema:
            return []  # a closed set, or a parsed type: its own check rejects anything else
        return [(path, schema.get("maxLength"))]
    if schema.get("type") == "array":
        return string_leaves(schema.get("items", {}), doc, (*path, "*"))
    out = []
    for key, prop in schema.get("properties", {}).items():
        out += string_leaves(prop, doc, (*path, key))
    return out


def with_value(baseline: dict[str, Any], path: tuple[str, ...], value: Any) -> dict[str, Any]:
    body = copy.deepcopy(baseline)
    node: Any = body
    for i, step in enumerate(path):
        last = i == len(path) - 1
        nxt = path[i + 1] if not last else None
        if step == "*":
            if not node:
                node.append(value if last else ([] if nxt == "*" else {}))
            if last:
                node[0] = value
            else:
                node = node[0]
        elif last:
            node[step] = value
        else:
            node = node.setdefault(step, [] if nxt == "*" else {})
    return body


def encode(body: dict[str, Any], raw_value: str) -> bytes:
    """The JSON body, the probe replaced by ``raw_value``: a JSON string literal, escapes raw."""
    return json.dumps(body).replace(json.dumps(PROBE), raw_value).encode()


def operations(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """``"METHOD /path"`` -> body schema, for every JSON-bodied write under /api/v1."""
    out: dict[str, dict[str, Any]] = {}
    for path, item in doc["paths"].items():
        for method, op in item.items():
            content = op.get("requestBody", {}).get("content", {})
            if method in ("post", "put", "patch") and "application/json" in content:
                out[f"{method.upper()} {path.removeprefix(API)}"] = content["application/json"][
                    "schema"
                ]
    return out


class _NoSender:
    async def send(self, target: SendTarget) -> str | None:
        return None


@pytest.fixture
async def admin_headers(app: ASGIApp) -> dict[str, dict[str, str]]:
    """Headers for the two kinds of caller: a platform admin who is also a tenant admin
    (reaches every user route's validation), and a service key with every scope (ingest)."""
    inner = app.app  # type: ignore[attr-defined]
    assert isinstance(inner, FastAPI)
    inner.state.senders = Senders(broker=None, vendor=_NoSender())
    # The assistant route refuses before it reads the body unless it is switched on; the
    # sweep never gets as far as calling the model.
    inner.state.settings = inner.state.settings.model_copy(update={"assistant_enabled": True})
    inner.state.model_factory = object()
    tenant = await make_tenant("acme")
    user = await make_user("root@acme.example", tenant=tenant, role="admin", platform_admin=True)
    _, key = await make_service_key(tenant, tuple(SERVICE_SCOPES))
    json_type = {"Content-Type": "application/json"}
    return {
        "user": {**auth_headers(user, tenant), **json_type},
        "key": {"Authorization": f"Bearer {key}", **json_type},
    }


async def _send(
    client: httpx.AsyncClient, op: str, headers: dict[str, dict[str, str]], content: bytes
) -> httpx.Response:
    method, template = op.split(" ", 1)
    url = API + template
    for name in ("alarm_id", "profile_id", "device_type_id", "device_id", "gateway_id"):
        url = url.replace("{" + name + "}", _ID)
    for name in ("integration_id", "member_id", "site_id", "zone_id", "tenant_id", "schedule_id"):
        url = url.replace("{" + name + "}", _ID)
    sent = headers["key"] if op in KEY_ROUTES else headers["user"]
    if op == "POST /auth/login":
        sent = {"Content-Type": "application/json"}
    return await client.request(method, url, content=content, headers=sent)


async def _openapi(client: httpx.AsyncClient) -> dict[str, Any]:
    return (await client.get(f"{API}/openapi.json")).json()


async def test_every_json_write_operation_has_a_baseline_or_a_skip(
    client: httpx.AsyncClient,
) -> None:
    ops = operations(await _openapi(client))
    unlisted = sorted(set(ops) - set(BASELINES) - set(SKIPS))
    assert not unlisted, f"add a baseline body (or a reasoned skip) for: {unlisted}"
    assert sorted((set(BASELINES) | set(SKIPS)) - set(ops)) == []


async def test_baseline_bodies_are_valid(
    client: httpx.AsyncClient, admin_headers: dict[str, dict[str, str]]
) -> None:
    """A baseline that already fails validation would make the sweeps below prove nothing."""
    bad = {}
    for op, baseline in BASELINES.items():
        if op in NO_POSITIVE_SWEEP:
            continue
        r = await _send(client, op, admin_headers, json.dumps(baseline).encode())
        if (
            (r.status_code == 401 and op != "POST /auth/login")
            or r.status_code in (403, 422)
            or r.status_code >= 500
        ):
            bad[op] = (r.status_code, r.text[:400])
    assert not bad, "\n".join(f"{k}: {v}" for k, v in bad.items())


async def test_unstorable_text_is_a_422_in_every_string_field(
    client: httpx.AsyncClient, admin_headers: dict[str, dict[str, str]]
) -> None:
    doc = await _openapi(client)
    ops = operations(doc)
    failures: list[str] = []
    probed = 0
    operations_swept = 0
    for op, schema in sorted(ops.items()):
        if op in SKIPS:
            continue
        leaves = string_leaves(schema, doc)
        operations_swept += bool(leaves)
        for path, _ in leaves:
            body = with_value(BASELINES[op], path, PROBE)
            for kind, raw in BAD_VALUES.items():
                probed += 1
                r = await _send(client, op, admin_headers, encode(body, raw))
                where = f"{op} {'.'.join(path)} [{kind}]"
                if r.status_code != 422:
                    failures.append(f"{where}: {r.status_code}")
                    continue
                assert r.json()["error"]["code"] == "validation_error"
    assert not failures, "\n".join(failures)
    # A floor, so a broken walker cannot pass by sweeping nothing.
    assert operations_swept >= 20
    assert probed >= 100


async def test_international_text_is_accepted_in_free_text_fields(
    client: httpx.AsyncClient, admin_headers: dict[str, dict[str, str]]
) -> None:
    doc = await _openapi(client)
    failures: list[str] = []
    probed = 0
    for op, schema in sorted(operations(doc).items()):
        if op in SKIPS or op in NO_POSITIVE_SWEEP:
            continue
        for path, max_length in string_leaves(schema, doc):
            if path[-1] not in FREE_TEXT_FIELDS or path in NOT_FREE_TEXT:
                continue
            probed += 1
            value = INTERNATIONAL[:max_length] if max_length else INTERNATIONAL
            body = with_value(BASELINES[op], path, value)
            r = await _send(client, op, admin_headers, json.dumps(body).encode())
            if r.status_code == 422 or r.status_code >= 500:
                failures.append(f"{op} {'.'.join(path)}: {r.status_code} {r.text[:150]}")
    assert not failures, "\n".join(failures)
    assert probed >= 15


# The sweep's probe is the whole value, so a field with a grammar (an email, a time zone)
# rejects it for being malformed. These put the bad character inside an otherwise valid value.
@pytest.mark.parametrize("bad", ["\\u0000", "\\ud800"])
@pytest.mark.parametrize(
    ("op", "field", "valid"),
    [
        ("POST /members", "email", "a{}@example.test"),
        ("POST /auth/login", "email", "a{}@example.test"),
        ("POST /auth/login", "tenant", "acme{}"),
        ("POST /auth/login", "password", "correct horse{}"),
        ("POST /members", "password", "a long enough password{}"),
    ],
)
async def test_unstorable_character_inside_an_otherwise_valid_value_is_a_422(
    client: httpx.AsyncClient,
    admin_headers: dict[str, dict[str, str]],
    op: str,
    field: str,
    valid: str,
    bad: str,
) -> None:
    body = {**BASELINES[op], field: PROBE}
    raw = '"' + valid.format(bad) + '"'
    r = await _send(client, op, admin_headers, encode(body, raw))
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "validation_error"


async def test_unknown_scope_error_does_not_echo_unencodable_input(
    client: httpx.AsyncClient, admin_headers: dict[str, dict[str, str]]
) -> None:
    body = {"name": "ingest", "scopes": [PROBE]}
    r = await _send(client, "POST /service-principals", admin_headers, encode(body, '"\\ud800"'))
    assert r.status_code == 422
    assert "\\ud800" not in r.text.lower()


async def test_unknown_scope_is_still_named(
    client: httpx.AsyncClient, admin_headers: dict[str, dict[str, str]]
) -> None:
    body = {"name": "ingest", "scopes": ["hierarchy:read", "no:such"]}
    r = await _send(client, "POST /service-principals", admin_headers, json.dumps(body).encode())
    assert r.status_code == 422
    assert "no:such" in r.text


async def test_description_longer_than_the_bound_is_a_422(
    client: httpx.AsyncClient, admin_headers: dict[str, dict[str, str]]
) -> None:
    for op in ("POST /sites/{site_id}/zones", "PATCH /zones/{zone_id}", "POST /device-types"):
        for length, expected_422 in (
            (DESCRIPTION_MAX_LENGTH, False),
            (DESCRIPTION_MAX_LENGTH + 1, True),
        ):
            body = with_value(BASELINES[op], ("description",), "x" * length)
            r = await _send(client, op, admin_headers, json.dumps(body).encode())
            assert (r.status_code == 422) is expected_422, f"{op} {length}: {r.status_code}"
