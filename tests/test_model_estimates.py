"""Exercise subscription profiles through the portable launcher with isolated fake CLIs."""

import json
from pathlib import Path
import re
import shutil
import sqlite3
import sys

import pytest

from test_portable_cli import FIXTURE, TOOL, invoke, planned


FAKE = r'''
import json, os, re, sys
from pathlib import Path
program = Path(sys.argv[0]).name
if program == "codex":
    assert "OPENAI_API_KEY" not in os.environ and "CODEX_API_KEY" not in os.environ
if sys.argv[1] == "app-server" or "--input-format" in sys.argv:
    sys.exit(1)  # Stand in for a CLI with no native settings protocol.
if sys.argv[1] == "auth":
    print(json.dumps({"loggedIn": "NO_CLAUDE_LOGIN" not in os.environ, "authMethod": "claude.ai"}))
    sys.exit()
if sys.argv[1] == "login":
    print("Logged in using ChatGPT" if "NO_LOGIN" not in os.environ else "Not logged in")
    sys.exit(int("NO_LOGIN" in os.environ))
prompt = sys.stdin.read()
folder = Path.cwd()
with Path(os.environ["CLI_TRACE"]).open("a") as trace:
    trace.write(f"{program} {folder.name}\n")
result = "PASS\nThe proof checks out."
if program == "codex" and "FAIL_READER" in os.environ:
    sys.exit(9)
if folder.name.endswith("citecheck") and (folder / "TASK-retry.md").exists():
    (folder / "citation-check.md").write_text(
        "# Citation report\n| Line | Quotation | Reference | Verdict | Fetched URL | Correction |\n"
        "| --- | --- | --- | --- | --- | --- |\nConfirmed: 0\nPartly: 0\nWrong: 0\nCould not fetch: 0\n")
if "EXHAUST_FIXES" in os.environ:
    if "gate-r" in folder.parent.name:
        if folder.parent.name.endswith("gate-r1"):
            result = "FAIL\nFinding G1: BLOCKING\nA definition is missing."
        else:
            result = ("FAIL\n| Previous finding | Resolution | Evidence |\n| --- | --- | --- |\n"
                      "| r1/reader-1/G1 | RESOLVED | Draft line 2 defines the term. |\n"
                      "| r1/reader-2/G1 | RESOLVED | Draft line 2 defines the term. |\n"
                      "Finding G2: BLOCKING\nScope: CHANGED\nThe edited paragraph lacks a premise.")
    elif "gatefix-r" in folder.name:
        old = next((folder / "previous").glob("assembled-v*.md"))
        number = int(re.search(r"v(\d+)", old.name)[1])
        (folder / f"assembled-v{number+1}.md").write_bytes(old.read_bytes())
        (folder / "gatefix-log.md").write_text("Edited old lines: none\n")
if program == "codex":
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": result}}))
else:
    response = {"type": "result", "subtype": "success", "result": result}
    if not folder.name.endswith("citecheck") or (folder / "TASK-retry.md").exists():
        response["usage"] = {"input_tokens": 12, "output_tokens": 3}
    print(json.dumps([{"subtype":"init", "apiKeySource":"none"}, response]))
'''


@pytest.fixture
def session(tmp_path, monkeypatch):
    project = tmp_path / "src"
    shutil.copytree(FIXTURE, project)
    programs = tmp_path / "bin"
    programs.mkdir()
    for name in ("elan", "lean", "lake", "git", "python3", "cc", "clang"):
        if path := shutil.which(name):
            (programs / name).symlink_to(path)
    fake = programs / "claude"
    fake.write_text(f"#!{sys.executable}\n" + FAKE)
    fake.chmod(0o755)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    trace = tmp_path / "calls"
    def cli(*args, **kwargs):
        return invoke(TOOL / "scripts/lean-exposition", project, tmp_path / "state", *args,
                      LEAN_EXPOSITION_BACKEND="claude", PATH=f"{programs}:/usr/bin:/bin", CLI_TRACE=str(trace), **kwargs)
    return cli, trace, programs


def select(run, steps):
    target = run / "target.toml"
    target.write_text(re.sub(r"^steps = .*", f"steps = {json.dumps(steps)}", target.read_text(), flags=re.M))
    jobs = run / "jobs"
    for step, name in (("revise", "assembled-v13.md"), ("audit2", "report.md"), ("citecheck", "citation-check.md")):
        folder = jobs / ("Example.tri_twice-" + step)
        folder.mkdir(exist_ok=True)
        text = "Sample proof.\n"
        if step == "revise":
            text += ("\n## Worked example\n\nFor the input $n=3$, the sum of the first three positive integers "
                     "is $1+2+3=6$. Doubling gives $2\u00d76=12$, which agrees with the product "
                     "$3\u00d74=12$ in the theorem.\n")
        (folder / name).write_text(text)


def report(run):
    return json.loads((run / "estimate.json").read_text())


def test_mixed_batch_cap_login_failure_and_partial_resume(session):
    cli, trace, programs = session
    run = planned(cli("plan", "--root", "tri_twice", "--profile", "mixed", "--call-cap", "1",
                      "--max-fix-rounds", "0", "--calibrate"))
    assert not trace.exists()
    select(run, ["gate", "gatefix"])
    for step, evidence in {
        "strategy": {"hardest_steps": [{"step": "Double the sum", "why_hard": "The increment must match",
                                       "model_calculation": "2(1+2)=6", "survives": "The increment",
                                       "unexplained": "none"}]},
        "scope": {},
        "supply": {},
    }.items():
        folder = run / "jobs" / f"Example.tri_twice-{step}"
        folder.mkdir()
        (folder / f"{step}.json").write_text(json.dumps(evidence))
    denied = cli("run", run.name, check=False)
    assert "2 pending exceeds call cap 1" in denied.stderr and not trace.exists()
    assert report(run)["calls"] == [2, 2]
    assert "missing codex" in cli("run", run.name, "--call-cap", "4", check=False).stderr
    assert not trace.exists()
    (programs / "codex").symlink_to(programs / "claude")
    missing = cli("run", run.name, NO_LOGIN="1", check=False)
    assert "gate-r1/reader-2" in missing.stderr and "codex login" in missing.stderr and not trace.exists()
    failed = cli("run", run.name, FAIL_READER="1", check=False)
    assert "provider exited 9" in failed.stderr
    with sqlite3.connect(run / "attempts.sqlite") as db:
        assert db.execute("SELECT outcome FROM starts JOIN finishes USING (id) WHERE backend='codex'").fetchone() == ("exit 9",)
    cli("estimate", run.name)
    assert len(trace.read_text().splitlines()) == 2
    assert report(run)["calls"] == [1, 1]
    assert [(r["role"], r["backend"], r["cached"]) for r in report(run)["jobs"]] == [
        ("gate/reader-1", "claude", True), ("gate/reader-2", "codex", False)]
    cli("run", run.name, OPENAI_API_KEY="dummy", CODEX_API_KEY="dummy")
    cli("estimate", run.name)
    assert report(run)["calls"] == [0, 0]
    assert report(run)["prior_attempts"] == 3 and report(run)["unknown_usage_attempts"] == 2


def test_claude_only_retries_and_calibration(session):
    cli, trace, _ = session
    run = planned(cli("plan", "--root", "tri_twice", "--calibrate", "--call-cap", "100"))
    first = report(run)
    assert first["profile"] == "session"
    assert sum(first["release_first_round"].values()) == 7
    assert first["seconds"] == first["input_tokens"] == [None, None]
    select(run, ["citecheck"])
    paused = cli("run", run.name, NO_CLAUDE_LOGIN="1", check=False)
    assert "Paused at citecheck (claude)" in paused.stderr and not trace.exists()
    paused = cli("run", run.name, "--time-cap", "0", check=False)
    assert "elapsed time budget reached" in paused.stderr and not trace.exists()
    cli("run", run.name, "--time-cap", "120")
    cli("estimate", run.name)
    assert report(run)["calls"] == [0, 0]
    assert report(run)["reported_tokens"] == {"input_tokens": 12, "output_tokens": 3}
    assert report(run)["unknown_usage_attempts"] == 1
    forced = cli("run", run.name, "--force", "citecheck", "--call-cap", "2", check=False)
    assert "exceeds call cap 2" in forced.stderr
    assert len(trace.read_text().splitlines()) == 2
    forecast = report(run)
    assert forecast["input_tokens"] == [12, 24]
    assert forecast["calls"] == [1, 2]
    assert forecast["by_stage"]["citecheck"]["output_tokens"] == [3, 6]
    assert "12–24 input / 3–6 output tokens" in forced.stdout
    assert forecast["seconds"][0] > 0 and forecast["jobs"][0]["measured_through"]
    with sqlite3.connect(run / "attempts.sqlite") as db:
        assert db.execute("SELECT kind FROM starts ORDER BY id").fetchall() == [("initial",), ("retry",)]
    retry_denied = cli("run", run.name, "--call-cap", "3", check=False)
    assert "3 prior calls + 1 pending exceeds call cap 3" in retry_denied.stderr
    assert len(trace.read_text().splitlines()) == 3


def test_full_gate_bound(session):
    cli, trace, _ = session
    run = planned(cli("plan", "--root", "tri_twice", "--max-fix-rounds", "2"))
    select(run, ["citecheck", "audit2", "gate", "gatefix"])
    target = run / "target.toml"
    # Exercise the finite estimate saved before late claim checks were enabled.
    target.write_text(target.read_text().replace("hardest_step_checks = true\n", ""))
    cli("estimate", run.name)
    assert report(run)["calls"] == [4, 15]  # prep stages, six readers, two fixes with up to two extra calls each
    pause = cli("run", run.name, "--call-cap", "5", EXHAUST_FIXES="1", check=False)
    assert "5 prior calls + 1 pending exceeds call cap 5" in pause.stderr
    cli("estimate", run.name)
    assert report(run)["calls"] == [3, 10]  # a known failed gate requires a fix AND two readers
    assert report(run)["calls_per_role"]["gate/reader-1"] == [1, 2]
    result = cli("run", run.name, "--call-cap", "15", EXHAUST_FIXES="1", check=False)
    assert "Gate loop status: max-rounds after gate-r3" in result.stdout, result.stdout + result.stderr
    assert len(trace.read_text().splitlines()) == 11
    cli("estimate", run.name)
    assert report(run)["calls"] == [0, 0]
