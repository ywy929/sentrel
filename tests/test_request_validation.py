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
from sqlalchemy import text
from starlette.types import ASGIApp

from sentrel.assistant.routes import AskBody
from sentrel.control.dispatch import Senders, SendTarget
from sentrel.db.session import system_session
from sentrel.identity.principal import SERVICE_SCOPES
from sentrel.schemas import DESCRIPTION_MAX_LENGTH
from sentrel.vendors.base import REGISTRY
from tests.conftest import auth_headers
from tests.factories import (
    make_device,
    make_device_type,
    make_service_key,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)

API = "/api/v1"
KEY = "<key>"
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
    "POST /alarms/{alarm_id}/acknowledge": {"notes": "seen"},
    "POST /alarms/{alarm_id}/clear": {"notes": "done"},
    "POST /alarms/{alarm_id}/shelve": {"until": SOON, "notes": "later"},
    "POST /alarms/{alarm_id}/unshelve": {"notes": "back"},
    "POST /assistant/ask": {"messages": [{"role": "user", "text": "hello"}]},
    "POST /auth/login": {"email": "someone@example.test", "password": "correct horse"},
    "POST /auth/switch": {"tenant": "acme"},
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
    "PUT /devices/{device_id}/flags/{channel_key}": {"state": "faulty", "note": "Reads -200"},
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

# Free-form object keys that a route checks only after it has loaded the device or device type
# (so a random id gives 404): swept by test_unstorable_free_form_keys_are_a_422_with_real_rows.
KEYS_NEED_REAL_ROWS = {
    "POST /devices/{device_id}/commands",
    "POST /devices/{device_id}/events",
    "POST /control-profiles",
    "PATCH /control-profiles/{profile_id}",
}

# The positive sweep skips these: a valid body would start a real model call.
NO_POSITIVE_SWEEP = {"POST /assistant/ask"}

# Field names that hold free text. Everything else has its own grammar (slugs, emails, keys,
# external ids, time zones, passwords, expressions, content types) and is left to the negative
# sweep alone.
FREE_TEXT_FIELDS = {"name", "description", "notes", "displayName", "unit", "hardwareId"}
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
    """Every string-typed leaf under ``schema``: ``(path, max_length)``.

    ``*`` is an array item; ``<key>`` is a key of a free-form object. A schema construct this
    cannot walk (a map with typed values) fails loudly, so it is never silently unswept.
    """
    schema = _resolve(schema, doc)
    if "allOf" in schema:
        out0: list[tuple[tuple[str, ...], int | None]] = []
        for part in schema["allOf"]:
            out0 += string_leaves(part, doc, path)
        return out0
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
    extra = schema.get("additionalProperties")
    if extra is True or extra == {}:
        out.append(((*path, KEY), None))  # a free-form object: its keys are caller text
    elif extra:
        raise AssertionError(f"{'.'.join(path)}: a map with typed values; teach the sweep")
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
        elif last and step == KEY:
            node[value] = 1  # a free-form object's key; the probe is the key itself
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


def _names_field(error: dict[str, Any], path: tuple[str, ...]) -> bool:
    """Whether some error's ``loc`` names the probed field (every named step, in order).

    Routes' own checks write a path as one dotted string (``steps.0.at``), so locs are split
    on dots; an unencodable key is not echoed, so ``<key>`` and ``*`` steps are not required.
    """
    wanted = [step for step in path if step not in ("*", KEY)]
    for item in error["details"]["errors"]:
        flat = [part for step in item["loc"][1:] for part in str(step).split(".")]
        it = iter(flat)
        if all(step in it for step in wanted):
            return True
    return False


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
            # A valid body would start a model call, so check it against its own model.
            AskBody.model_validate(baseline)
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
            if path[-1] == KEY and op in KEYS_NEED_REAL_ROWS:
                continue
            body = with_value(BASELINES[op], path, PROBE)
            for kind, raw in BAD_VALUES.items():
                probed += 1
                r = await _send(client, op, admin_headers, encode(body, raw))
                where = f"{op} {'.'.join(path)} [{kind}]"
                if r.status_code != 422:
                    failures.append(f"{where}: {r.status_code}")
                    continue
                error = r.json()["error"]
                assert error["code"] == "validation_error"
                if not _names_field(error, path):
                    failures.append(f"{where}: 422 for another field: {error['details']}")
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


async def test_unstorable_free_form_keys_are_a_422_with_real_rows(
    client: httpx.AsyncClient, admin_headers: dict[str, dict[str, str]]
) -> None:
    """A key of a command's params or an event's body, with a device and type that exist.

    The 422 must carry no unencodable text (the key is not echoed) and the call never 500s.
    """
    tenant = await make_tenant("borealis")
    site = await make_site(tenant)
    device_type = await make_device_type(tenant)
    async with system_session() as s:
        await s.execute(
            text("update device_types set commands = cast(:c as jsonb) where id = :id"),
            {
                "c": json.dumps(
                    [
                        {
                            "name": "set_target",
                            "params": [{"key": "value", "dataType": "number"}],
                        }
                    ]
                ),
                "id": device_type.id,
            },
        )
    device = await make_device(await make_zone(site), device_type)
    user = await make_user("root@borealis.example", tenant=tenant, role="admin")
    _, key = await make_service_key(tenant, tuple(SERVICE_SCOPES))
    json_type = {"Content-Type": "application/json"}
    headers = {
        "user": {**auth_headers(user, tenant), **json_type},
        "key": {"Authorization": f"Bearer {key}", **json_type},
    }
    steps = {"at": "06:00", "command": "set_target", "params": {"value": 1}}
    created = await client.post(
        f"{API}/control-profiles",
        json={"name": "Night", "deviceTypeId": str(device_type.id), "steps": [steps]},
        headers=headers["user"],
    )
    assert created.status_code == 201
    profile_id = created.json()["id"]
    cases: list[tuple[str, str, dict[str, Any]]] = [
        (
            "POST",
            f"/devices/{device.id}/commands",
            {"name": "set_target", "params": {"value": 1, PROBE: 1}},
        ),
        (
            "POST",
            "/control-profiles",
            {
                "name": "N",
                "deviceTypeId": str(device_type.id),
                "steps": [{**steps, "params": {"value": 1, PROBE: 1}}],
            },
        ),
        (
            "PATCH",
            f"/control-profiles/{profile_id}",
            {"steps": [{**steps, "params": {"value": 1, PROBE: 1}}]},
        ),
        (
            "POST",
            f"/devices/{device.id}/events",
            {"events": [{"type": "door.open", "ts": TS, "body": {PROBE: 1}}]},
        ),
    ]
    for method, path, body in cases:
        for kind, raw in BAD_VALUES.items():
            sent = headers["key"] if path.endswith("/events") else headers["user"]
            r = await client.request(method, API + path, content=encode(body, raw), headers=sent)
            assert r.status_code == 422, f"{method} {path} [{kind}]: {r.status_code}"
            assert r.json()["error"]["code"] == "validation_error"
