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


def test_command_spec_rejects_bad_names_duplicates_and_bounds() -> None:
    bad: list[Any] = [
        [{"name": "Start"}],
        [{"name": "a"}, {"name": "a"}],
        [{"name": "a", "params": [{"key": "x", "dataType": "number"}] * 2}],
        [{"name": "a", "params": [{"key": "x", "dataType": "number", "min": 5, "max": 1}]}],
        [{"name": "a", "params": [{"key": "x", "dataType": "boolean", "min": 0}]}],
        [{"name": f"c{i}"} for i in range(21)],
    ]
    for case in bad:
        with pytest.raises(ValidationError):
            _commands.validate_python(case)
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
