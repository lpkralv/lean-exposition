from pathlib import Path

import run_pipeline as pipeline


def fake_config(base, **overrides):
    return pipeline.Config({
        "target": "fake", "root": "Demo.root", "module": "Demo.Module",
        "archive_source": "lean", "tool_dir": "tool", "work_dir": str(base / "work"),
        "answer_key_dir": "keys", "grade_keys": ["A"], "steps": [step for step in pipeline.ORDER if step not in {"rewrite", "claimcheck"}],
        "models_file": str(Path(__file__).parent / "fixtures/codex-routing.toml"),
    } | overrides, base)
