import json
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "engine"))
from model_config import Model


def test_model_from_json_round_trip_is_hashable():
    model = Model("codex", "example-deep", "high", "OpenAI", ("codex", "exec"))
    again = Model(**json.loads(json.dumps(asdict(model))))
    assert isinstance(again.command, tuple)
    assert hash(again) == hash(model)
    assert {again: 1}[model] == 1
