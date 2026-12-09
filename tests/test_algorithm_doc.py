"""Check that the function cards describe the runner's current registry."""

import re
from pathlib import Path

from algorithm_cards import common_guarantees, parse_cards
from run_pipeline import ORDER, STEPS


HERE = Path(__file__).resolve().parents[1] / "src/engine"


def registered_paths(field):
    # The card lists the registry entries before any runner-managed paths.
    registered = field.partition(" + ")[0]
    if registered == "none":
        return ()
    return tuple(path.strip() for path in registered.split(","))


def test_algorithm_doc_matches_step_registry():
    text = (HERE / "ALGORITHM.md").read_text(encoding="utf-8")
    cards = parse_cards(text)
    assert common_guarantees(text)
    assert set(cards) == set(STEPS)
    assert tuple(cards) == ORDER

    for name, card in cards.items():
        spec = STEPS[name]
        reads = tuple(f"{source}/{path}" for source, *paths in spec.inputs for path in paths)
        assert card["level"] == spec.level, name
        assert registered_paths(card["reads"]) == reads, name
        assert registered_paths(card["writes"]) == spec.outputs, name
        for body in card["body"].split(" | "):
            assert re.fullmatch(r"tasks/[\w-]+\.md", body), (name, body)
            assert (HERE.parents[1] / "prompts" / body).is_file(), (name, body)
