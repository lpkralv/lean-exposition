"""Exercise plan and resume through the installed launcher with a local model stub."""

import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys

import pytest


TOOL = Path(__file__).resolve().parent
FIXTURE = TOOL / "pipeline/fixtures/triangular"


def stub_models(tmp_path):
    stub = tmp_path / "provider.py"
    stub.write_text("""
from pathlib import Path
import os, signal, sys
step = sys.argv[1]
if step == "strategy" and Path(__file__).with_suffix(".interrupt").exists():
    Path("strategy.md").write_text("partial")
    os.killpg(os.getpgrp(), signal.SIGKILL)
outputs = {"status": ["status.json", "status.md", "reads.log"],
           "why": ["why5-a.json", "why5-a.md", "reads.log"],
           "related": ["related-work.md", "related-work.json"],
           "strategy": ["strategy.json", "strategy.md", "reads.log"]}
for name in outputs[step]:
    Path(name).write_text("{}" if name.endswith(".json") else "completed " + step)
""")
    return template_models(tmp_path, [sys.executable, str(stub), "{step}"])


def template_models(tmp_path, argv):
    models = tmp_path / "models.toml"
    command = json.dumps(argv)
    models.write_text(f"""
refuse_api_key = false
[models.stub]
backend = "template"
effort = "low"
model = "fixture"
family = "fixture"
command = {command}
[levels]
light = "stub"
standard = "stub"
deep = "stub"
intensive = "stub"
[panels]
review = ["stub"]
gate = ["stub"]
grade = ["stub"]
""")
    return models


def invoke(cli, cwd, state, *args, check=True, **env):
    result = subprocess.run([cli, *args], cwd=cwd, capture_output=True, text=True,
                            start_new_session=True, timeout=180,
                            env=os.environ | {"XDG_STATE_HOME": str(state)} | env)
    if check:
        assert result.returncode == 0, result.stdout + result.stderr
    return result


def planned(result):
    return Path(re.search(r"^Run directory: (.+)$", result.stdout, re.M)[1])


@pytest.mark.parametrize("installed", [False, True], ids=["git-checkout", "read-only-install"])
def test_plan_interrupt_resume_and_invalidate(tmp_path, installed):
    project = tmp_path / "Lean checkout"
    shutil.copytree(FIXTURE, project, ignore=shutil.ignore_patterns(".lake"))
    subprocess.run(["git", "init", "-q", project], check=True)
    tree = TOOL
    if installed:
        tree = tmp_path / "installed tool"
        shutil.copytree(TOOL, tree, ignore=shutil.ignore_patterns("__pycache__", ".lake", "dry-run", "out"))
        for path in [*tree.rglob("*"), tree]:
            path.chmod(path.stat().st_mode & ~0o222)
    cli = tree / "bin/lean-exposition"
    state = tmp_path / "state"
    models = stub_models(tmp_path)
    plan = invoke(cli, project, state, "plan", "--project", ".", "--root", "tri_twice", "--models", models, "--call-cap", "100")
    run = planned(plan)
    assert "theorem tri_twice (n : Nat) : 2 * tri n = n * (n + 1)" in plan.stdout
    summary, details = plan.stdout.split("Detailed breakdown by stage and role")
    assert summary.startswith("Example.tri_twice in Example")
    assert summary.index("theorem tri_twice") < summary.index("Whole-plan estimate") < summary.index("Run ID")
    assert "3 project declarations after grouping" in summary
    assert "9 lack source line ranges" in summary
    assert "Counter(" not in plan.stdout
    for role in ("v7", "gatefix-r1"):
        assert role not in summary and role in details
    assert run.parent == state.resolve() / "lean-exposition"
    target = run / "target.toml"
    target.write_text(re.sub(r"^steps = .*", 'steps = ["status", "why", "related", "strategy"]',
                             target.read_text(), flags=re.M))
    marker = tmp_path / "provider.interrupt"
    marker.touch()
    interrupted = invoke(cli, project, state, "run", run.name, check=False, INTERRUPT_STUB="1")
    assert interrupted.returncode == -signal.SIGKILL, interrupted.stdout + interrupted.stderr
    marker.unlink()
    strategy = run / "jobs/Example.tri_twice-strategy/strategy.md"
    assert strategy.read_text() == "partial"
    status = invoke(cli, project, state, "status", run.name)
    assert "build-and-plan: current" in status.stdout and "strategy: incomplete" in status.stdout
    invoke(cli, project, state, "estimate", run.name)
    estimate = json.loads((run / "estimate.json").read_text())
    assert (estimate["prior_attempts"], estimate["unknown_usage_attempts"]) == (4, 4)
    assert estimate["calls_per_role"] == {"status": [0, 0], "why": [0, 0], "related": [0, 0], "strategy": [1, 1]}

    resumed = invoke(cli, project, state, "run", run.name)
    for step in ("build-and-plan", "status", "why", "related"):
        assert step + ": skipped" in resumed.stdout
    assert strategy.read_text() == "completed strategy"
    assert "strategy: ok" in invoke(cli, project, state, "status", run.name).stdout

    helper = project / "Example/Basic.lean"
    helper.write_text(helper.read_text() + "\n-- edited dependency\n")
    assert f"input changed: {helper}" in invoke(cli, project, state, "status", run.name).stdout
    rebuilt = invoke(cli, project, state, "run", run.name)
    assert (run / "build/project/Example/Basic.lean").read_bytes() == helper.read_bytes()
    for step in ("build-and-plan", "status", "why", "related", "strategy"):
        assert step + ": ok" in rebuilt.stdout
    assert not (project / ".lake").exists()
    if installed:
        assert not list(tree.rglob("__pycache__"))
        # Restore directory permissions for pytest's temporary-directory cleanup.
        for path in [tree, *tree.rglob("*")]:
            if path.is_dir():
                path.chmod(0o755)


def test_ambiguous_root_and_isolated_state(tmp_path):
    project = tmp_path / "src"
    shutil.copytree(FIXTURE, project)
    (project / "Namesake.lean").write_text("namespace Another\ntheorem tri_twice : True := trivial\nend Another\n")
    cli = TOOL / "bin/lean-exposition"
    state = tmp_path / "state"
    args = ("plan", "--backend", "codex", "--root", "tri_twice")
    error = invoke(cli, project, state, *args, check=False)
    assert error.returncode == 1
    assert "Example.tri_twice --module Example" in error.stderr
    assert "Another.tri_twice --module Namesake" in error.stderr
    first = planned(invoke(cli, project, state, *args, "--module", "Example"))
    second = planned(invoke(cli, project, state, "plan", "--backend", "codex", "--root", "Example.product_step",
                            "--main-theorem", "Example.tri_twice"))
    assert second != first
    for run, root in [(first, "Example.tri_twice"), (second, "Example.product_step")]:
        assert json.loads((run / "build/planner/units4.json").read_text())["main_theorem"] == root
        assert (run / "build/project/root-axioms.log").read_text().startswith(f"'{root}'")
    assert 'main_theorem = "Example.tri_twice"' in (second / "target.toml").read_text()


def test_locked_dependency_and_build_tool_fingerprints(tmp_path):
    project = tmp_path / "project"
    shutil.copytree(FIXTURE, project)
    dep = tmp_path / "dependency"
    dep.mkdir()
    (dep / "lakefile.toml").write_text('name = "helper"\n[[lean_lib]]\nname = "Helper"\n')
    source = dep / "Helper.lean"
    source.write_text("theorem Helper.two_mul (n : Nat) : 2 * n = n + n := Nat.two_mul n\n")
    helper = project / "Example/Basic.lean"
    helper.write_text("import Helper\n" + helper.read_text().replace("Nat.two_mul", "Helper.two_mul"))
    with (project / "lakefile.toml").open("a") as config:
        config.write('\n[[require]]\nname = "helper"\npath = "../dependency"\n')
    subprocess.run(["lake", "update"], cwd=project, check=True)
    subprocess.run(["lake", "build"], cwd=project, check=True)
    install = tmp_path / "tools"
    shutil.copytree(TOOL, install, ignore=shutil.ignore_patterns("__pycache__", ".lake", "dry-run", "out"))
    cli = install / "bin/lean-exposition"
    state = tmp_path / "state"
    run = planned(invoke(cli, project, state, "plan", "--backend", "codex", "--root", "Example.tri_twice", "--call-cap", "100"))
    config = run / "target.toml"
    config.write_text(re.sub(r"^steps = .*", 'steps = ["build-and-plan"]', config.read_text(), flags=re.M))
    cached = dep / ".lake/build/lib/lean/Helper.olean"
    original = cached.read_bytes()
    axioms = run / "build/project/root-axioms.log"
    assert "does not depend on any axioms" in axioms.read_text()
    source.write_text(source.read_text().replace(":= Nat.two_mul n", ":= sorry"))
    assert f"input changed: {source}" in invoke(cli, project, state, "status", run.name).stdout
    refused = invoke(cli, project, state, "run", run.name, check=False)
    assert refused.returncode and "Dependency trace check failed" in refused.stderr
    assert cached.read_bytes() == original and not axioms.exists()
    subprocess.run(["lake", "build"], cwd=project, check=True)
    assert "build-and-plan: ok" in invoke(cli, project, state, "run", run.name).stdout
    assert "sorryAx" in axioms.read_text()
    rebuilt = cached.read_bytes()
    cached.write_bytes(original)
    assert "Helper.olean" in invoke(cli, project, state, "status", run.name).stdout
    cached.write_bytes(rebuilt)
    assert "build-and-plan: current" in invoke(cli, project, state, "status", run.name).stdout
    tool = install / "pipeline/build_and_plan.py"
    tool.write_text(tool.read_text() + "\n# New build tool revision\n")
    assert f"input changed: {tool}" in invoke(cli, project, state, "status", run.name).stdout
    assert "build-and-plan: ok" in invoke(cli, project, state, "run", run.name).stdout
    assert "build-and-plan: current" in invoke(cli, project, state, "status", run.name).stdout


def test_same_component_roots_reach_writer_as_one_unit(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(TOOL / "pipeline"))
    from portable_cli import load_run

    project = TOOL / "pipeline/fixtures/folded-cycles"
    roots = ["Example.Box", "Example.box_eta"]
    run = planned(invoke(TOOL / "bin/lean-exposition", project, tmp_path / "state",
                         "plan", "--backend", "codex", "--root", roots[0], "--root", roots[1]))
    build = run / "build"
    coverage = json.loads((build / "coverage.json").read_text())
    assert coverage["roots"] == roots
    with sqlite3.connect(build / "planner/oplog.sqlite") as db:
        assert db.execute("select count(*) from oplog where node in (?, ?)", roots).fetchone() == (1,)
        served, = db.execute("select roots_served from measures where graph='full' and node=?",
                             (roots[0],)).fetchone()
        assert json.loads(served) == roots
    pack = (build / "root.lean.txt").read_text()
    assert pack.count("-- Key result") == 1
    assert "theorem box_eta (b : Box)" in pack and "structure Box where" in pack

    _, runner = load_run(run)
    writer, = runner.jobs("writer", planning=True)
    for source, _ in writer.inputs:
        if not source.exists():
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text("{}")
    runner.stage(writer, {})
    packet = json.loads((writer.folder / "units4.json").read_text())
    unit, = [u for u in packet["spine_units"] if u.get("covered_roots")]
    assert unit["id"] == roots[0]
    assert unit["covered_roots"] == roots
    key_slice, = [entry for entry in packet["slices"] if entry["declaration"] == unit["id"]]
    sliced = (writer.folder / key_slice["slice"]).read_text()
    assert "theorem box_eta (b : Box) : Box.mk b.tree = b := by\n  cases b\n  rfl" in sliced
    assert "rightInv := Example.box_eta" in sliced
    members = {m["id"]: m for m in unit["condensed_members"]}
    assert set(members) == {*roots, "Example.Box.proxyTypeEquiv", "Example.Box.tree"}
    assert members["Example.box_eta"]["proof"] == "by\n  cases b\n  rfl"
    assert members["Example.Box"]["statement"] == "structure Box where\n  tree : Tree"
    proxy = members["Example.Box.proxyTypeEquiv"]
    assert proxy["statement"] == "def Example.Box.proxyTypeEquiv : Example.Iso Example.Tree Example.Box"
    assert "rightInv := Example.box_eta" in proxy["proof"]
    assert "self.1" in members["Example.Box.tree"]["proof"]
