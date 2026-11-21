import math
from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError

from sentrel.control.spec import CommandInvalid, Commands, CommandSpec, ParamSpec, validate_command

_commands: TypeAdapter[Commands] = TypeAdapter(Commands)

SPECS = [
    CommandSpec(
        name="set_setpoint",
        params=[ParamSpec(key="value", data_type="number", min=-30, max=10)],
    ),
    CommandSpec(name="start_defrost"),
    CommandSpec(
        name="set_fan",
        params=[
            ParamSpec(key="speed", data_type="integer", min=0, max=3),
            ParamSpec(key="boost", data_type="boolean"),
        ],
    ),
]


@pytest.mark.parametrize(
    ("case", "fragment"),
    [
        pytest.param([{"name": "Start"}], "pattern", id="uppercase-name"),
        pytest.param([{"name": "a"}, {"name": "a"}], "duplicate command name: a", id="dup-name"),
        pytest.param(
            [{"name": "a", "params": [{"key": "x", "dataType": "number"}] * 2}],
            "duplicate parameter key: x",
            id="dup-param",
        ),
        pytest.param(
            [{"name": "a", "params": [{"key": "x", "dataType": "number", "min": 5, "max": 1}]}],
            "min must not exceed max",
            id="min-above-max",
        ),
        pytest.param(
            [{"name": "a", "params": [{"key": "x", "dataType": "boolean", "min": 0}]}],
            "apply only to number and integer",
            id="min-on-boolean",
        ),
        pytest.param([{"name": f"c{i}"} for i in range(21)], "at most 20", id="21-commands"),
    ],
)
def test_command_spec_rejects_bad_names_duplicates_and_bounds(
    case: list[dict[str, Any]], fragment: str
) -> None:
    with pytest.raises(ValidationError, match=fragment):
        _commands.validate_python(case)


def test_command_spec_accepts_twenty_commands() -> None:
    assert len(_commands.validate_python([{"name": f"c{i}"} for i in range(20)])) == 20


@pytest.mark.parametrize(
    ("name", "params", "field"),
    [
        ("nope", {}, "name"),
        ("set_setpoint", {}, "params.value"),
        ("set_setpoint", {"value": 1, "x": 1}, "params.x"),
        ("set_setpoint", {"value": True}, "params.value"),
        ("set_setpoint", {"value": "1"}, "params.value"),
        ("set_setpoint", {"value": math.nan}, "params.value"),
        ("set_setpoint", {"value": math.inf}, "params.value"),
        ("set_setpoint", {"value": -31}, "params.value"),
        ("set_setpoint", {"value": 11}, "params.value"),
        ("set_setpoint", {"value": 10**400}, "params.value"),
        ("set_fan", {"speed": 10**400, "boost": True}, "params.speed"),
        ("set_fan", {"speed": 1.5, "boost": True}, "params.speed"),
        ("set_fan", {"speed": True, "boost": True}, "params.speed"),
        ("set_fan", {"speed": 4, "boost": True}, "params.speed"),
        ("set_fan", {"speed": 1, "boost": 1}, "params.boost"),
        ("start_defrost", {"x": 1}, "params.x"),
    ],
)
def test_validate_command_refuses(name: str, params: dict[str, object], field: str) -> None:
    with pytest.raises(CommandInvalid) as excinfo:
        validate_command(SPECS, name, params)
    assert excinfo.value.field == field and excinfo.value.message


def test_validate_command_accepts_and_normalises() -> None:
    assert validate_command(SPECS, "start_defrost", {}) == {}
    out = validate_command(SPECS, "set_setpoint", {"value": -18})
    assert out == {"value": -18.0} and isinstance(out["value"], float)
    out = validate_command(SPECS, "set_fan", {"speed": 2, "boost": False})
    assert out == {"speed": 2, "boost": False} and type(out["speed"]) is int
