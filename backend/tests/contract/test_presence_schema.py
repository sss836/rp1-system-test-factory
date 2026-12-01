"""T7: NativePresence and docs/contracts/whole-machine-presence.schema.json agree."""

import json
from pathlib import Path

import pytest
from app.api.routes.factory import NativePresence
from jsonschema import Draft202012Validator
from pydantic import ValidationError

SCHEMA = json.loads(
    (Path(__file__).resolve().parents[3] / "docs/contracts/whole-machine-presence.schema.json")
    .read_text(encoding="utf-8")
)
VALIDATOR = Draft202012Validator(SCHEMA)
ROBOT = {"robot_id": "robot-1", "online": True, "model": "24轴", "asset_id": 7, "run": {"name": "x"}}
BASE = {"station_name": "工位", "robots": [ROBOT]}


def schema_ok(payload):
    return VALIDATOR.is_valid(payload)


def model_ok(payload):
    try:
        NativePresence.model_validate(payload)
    except ValidationError:
        return False
    return True


def test_schema_is_valid_draft_2020_12():
    Draft202012Validator.check_schema(SCHEMA)


@pytest.mark.parametrize(
    "payload",
    [
        BASE,
        BASE | {"robots": []},
        BASE | {"sharing_interval_seconds": 30},
        BASE | {"sharing_interval_seconds": 300},
        BASE | {"sharing_interval_seconds": 600},
        BASE | {"sharing_interval_seconds": None, "source_id": None},
        BASE | {"source_id": "PC-01", "software_version": "0.4.6", "workstation_type": "MFG"},
        BASE | {"robots": [{"robot_id": "r", "online": False}]},
        BASE | {"robots": [ROBOT | {"model": None, "asset_id": "a-1", "run": None}]},
        # Unknown fields are ignored by the server, so the schema allows them too.
        BASE | {"extra": 1},
    ],
)
def test_accepted_payloads_agree(payload):
    assert schema_ok(payload) and model_ok(payload)


@pytest.mark.parametrize(
    "payload",
    [
        {"robots": []},
        {"station_name": "工位"},
        BASE | {"station_name": ""},
        BASE | {"station_name": "x" * 129},
        BASE | {"source_id": "x" * 101},
        BASE | {"sharing_interval_seconds": 29},
        BASE | {"sharing_interval_seconds": 601},
        BASE | {"sharing_interval_seconds": 300.5},
        BASE | {"sharing_interval_seconds": "300"},
        BASE | {"sharing_interval_seconds": True},
        BASE | {"robots": [ROBOT] * 33},
        BASE | {"robots": [{"online": True}]},
        BASE | {"robots": [ROBOT | {"robot_id": ""}]},
        BASE | {"robots": [ROBOT | {"online": "yes"}]},
        BASE | {"robots": [ROBOT | {"model": "30轴"}]},
        BASE | {"robots": [ROBOT | {"asset_id": 1.5}]},
        BASE | {"robots": [ROBOT | {"run": []}]},
        BASE | {"software_version": "x" * 129},
        BASE | {"workstation_type": "x" * 65},
    ],
)
def test_rejected_payloads_agree(payload):
    assert not schema_ok(payload) and not model_ok(payload)
