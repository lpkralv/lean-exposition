"""Follow the explain skill's shell commands in a caller's Lake project."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys

import pytest

from test_portable_cli import FIXTURE, TOOL, planned, template_models


def test_explain_plan_estimate_and_approved_run(tmp_path):
    project = tmp_path / "reader's project"
    shutil.copytree(FIXTURE, project, ignore=shutil.ignore_patterns(".lake"))
    skill = (TOOL / "skills/explain/SKILL.md").read_text()
    setup, plan, estimate, run = re.findall(r"```sh\n(.*?)```", skill, re.S)
    models = template_models(tmp_path, [sys.executable, "-B", str(TOOL / "tests/fixtures" / "markdown_stub.py"),
                                       "{step}", "{output_file}"])
    local_bin = tmp_path / "installed bin"
    subprocess.run([TOOL / "install-launcher", local_bin], check=True)
    state_dir = tmp_path / "custom state"
    env = os.environ | {"PATH": str(local_bin) + os.pathsep + os.environ["PATH"], "state_dir": str(state_dir),
                        "root": "Example.tri_twice", "models": str(models), "call_cap": "100", "draft_only": "1"}

    env.pop("CLAUDE_PLUGIN_ROOT", None)

    def shell(command):
        result = subprocess.run(["sh", "-ec", setup + command], cwd=project, env=env,
                                capture_output=True, text=True, timeout=180)
        assert result.returncode == 0, result.stdout + result.stderr
        return result

    preview = shell(plan.strip() + ' --audience "a graduate seminar"')
    directory = planned(preview)
    assert directory.parent == state_dir.resolve()
    assert "Intended reader: a graduate seminar" in preview.stdout
    assert "Example.tri_twice in Example (Example.lean:5)" in preview.stdout
    assert json.loads((directory / "plan.json").read_text())["project"] == str(project.resolve())
    env["run_id"] = directory.name
    assert "Prior attempts: 0" in shell(estimate).stdout
    with sqlite3.connect(directory / "attempts.sqlite") as db:
        assert db.execute("select count(*) from starts").fetchone() == (0,)

    result = shell(run).stdout
    fields = dict(line.split(": ", 1) for line in result.splitlines() if ": " in line)
    draft = Path(fields["Credited Markdown"]).read_bytes()
    assert b"## About this document" in draft and b"# Twice the triangular sum" in draft
    assert hashlib.sha256(draft).hexdigest() == fields["SHA-256"]
    assert "- Root build: succeeded." in Path(fields["Lean facts"]).read_text()
    assert "Remaining unconfirmed: 0" in Path(fields["Citation ledger"]).read_text()
    assert fields["Internal gate"] == "PASS (passed, round 1)"
    assert fields["Run ID"] == directory.name
    writer_task = directory / "jobs/Example.tri_twice-writer/TASK.md"
    assert "Reader: a graduate seminar." in writer_task.read_text()


def test_explain_defaults_to_auto_with_recorded_state_directory(tmp_path):
    skill = (TOOL / "skills/explain/SKILL.md").read_text()
    setup, plan, _, run = re.findall(r"```sh\n(.*?)```", skill, re.S)
    launcher = tmp_path / "lean-exposition"
    launcher.write_text('#!/bin/sh\nprintf "%s\n" "$@"\n')
    launcher.chmod(0o755)
    state = str(tmp_path / "custom state")
    env = os.environ | dict(PATH=str(tmp_path) + os.pathsep + os.environ["PATH"], state_dir=state,
                            backend="codex", root="Example.tri_twice", run_id="example", call_cap="60")
    for key in ("draft_only", "models", "profile", "form", "no_accept", "front_matter"):
        env.pop(key, None)
    planned = subprocess.run(["sh", "-ec", setup + plan], env=env, text=True, capture_output=True, check=True)
    assert planned.stdout.splitlines() == [
        "--state-dir", state, "plan", "--project", ".", "--root", "Example.tri_twice", "--backend", "codex",
    ]
    launched = subprocess.run(["sh", "-ec", setup + run], env=env, text=True, capture_output=True, check=True)
    assert launched.stdout.splitlines() == ["--state-dir", state, "auto", "example", "--call-cap", "60"]


@pytest.mark.skipif(not shutil.which("claude"), reason="fresh-session discovery requires Claude Code")
def test_fresh_session_routes_theorem_request_to_plan(tmp_path):
    project = tmp_path / "new reader"
    shutil.copytree(FIXTURE, project, ignore=shutil.ignore_patterns(".lake"))
    env = os.environ | dict(CLAUDE_CONFIG_DIR=str(tmp_path / "empty-config"),
                            XDG_STATE_HOME=str(tmp_path / "empty-state"),
                            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
    # Initialize a real session to discover its skill catalog. Sending only the
    # control request (no user turn) keeps Claude's model out of this test.
    init = dict(type="control_request", request_id="init", request={"subtype": "initialize"})
    session = subprocess.run(
        ["claude", "-p", "--bare", "--plugin-dir", str(TOOL), "--no-session-persistence",
         "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"],
        cwd=project, env=env, input=json.dumps(init) + "\n", text=True,
        capture_output=True, check=True, timeout=30)
    events = [json.loads(line) for line in session.stdout.splitlines()]
    catalog = next(e["response"]["response"]["commands"] for e in events
                   if e["type"] == "control_response" and e["response"]["request_id"] == "init")

    # Stand in for semantic selection with vocabulary overlap across the loaded
    # plugin's descriptions. Require a unique match before running any skill.
    request = "Please explain the proof of the Lean theorem Example.tri_twice."
    words = set(re.findall(r"[a-z]+", request.lower())) - {"please", "the", "of"}
    scores = {entry["name"]: len(words.intersection(re.findall(r"[a-z]+", entry["description"].lower())))
              for entry in catalog if entry["name"].startswith("lean-exposition:")}
    winners = [name for name, score in scores.items() if score == max(scores.values())]
    assert winners == ["lean-exposition:explain"]
    skill = TOOL / "skills" / winners[0].split(":")[1] / "SKILL.md"
    _, frontmatter, instructions = skill.read_text().split("---", 2)
    # The initialization catalog also includes commands reserved for manual invocation.
    assert not re.search(r"^disable-model-invocation:\s*true\s*$", frontmatter, re.M | re.I)
    setup, plan, *_ = re.findall(r"```sh\n(.*?)```", instructions, re.S)
    root = re.search(r"\b[A-Z]\w*\.\w+", request)[0]
    result = subprocess.run(["sh", "-ec", setup + plan], cwd=project, text=True, capture_output=True,
                            check=True, timeout=180, env=env | dict(CLAUDE_PLUGIN_ROOT=str(TOOL), LEAN_EXPOSITION_BACKEND="claude", root=root))
    saved = json.loads((planned(result) / "plan.json").read_bytes())
    assert (saved["root"], saved["project"]) == ("Example.tri_twice", str(project.resolve()))
