"""Characterize the first legacy Pass A boundary for Example.tri_twice."""

from pathlib import Path
import json
import sqlite3
import sys
import shutil
import subprocess


TOOL = Path(__file__).resolve().parent
FIXTURE = TOOL / "pipeline" / "fixtures" / "triangular"


def test_built_tri_twice_is_axiom_free(tmp_path):
    targets = tmp_path / "local projects"
    project = targets / FIXTURE.name
    shutil.copytree(FIXTURE, project, ignore=shutil.ignore_patterns(".lake"))
    subprocess.run(["lake", "build"], cwd=project, check=True)
    probe = subprocess.run(
        ["lake", "env", "lean", "--stdin"], cwd=project, text=True,
        input=("import Example\n"
               "example (n : Nat) : 2 * Example.tri n = n * (n + 1) := Example.tri_twice n\n"
               "#print axioms Example.tri_twice\n"),
        capture_output=True, check=True,
    )
    assert "'Example.tri_twice' does not depend on any axioms" in probe.stdout

def build_plan(project, output, cache, *, root="Example.tri_twice", module="Example"):
    return subprocess.run(
        [sys.executable, "-B", TOOL / "pipeline/build_and_plan.py",
         "--project", project, "--module", module, "--root", root,
         "--out-dir", output, "--cache-dir", cache, "--checked-release"],
        capture_output=True, text=True,
    )


def test_tri_twice_portable_build_and_plan(tmp_path):
    project = tmp_path / "original checkout"
    shutil.copytree(FIXTURE, project, ignore=shutil.ignore_patterns(".lake"))
    # A broken file outside the import closure must not enter the build.
    (project / "Example/Broken.lean").write_text("invalid Lean\n")
    before = {p.relative_to(project): p.read_bytes() for p in project.rglob("*") if p.is_file()}
    out = tmp_path / "plan"
    result = build_plan(project, out, tmp_path / "cache")
    assert result.returncode == 0, result.stderr
    assert before == {p.relative_to(project): p.read_bytes() for p in project.rglob("*") if p.is_file()}
    copy = out / "project"
    assert not (copy / "Example/Broken.lean").exists()
    assert (copy / "root-axioms.log").read_text().strip() == "'Example.tri_twice' does not depend on any axioms"
    assert "Local import closure lines: 24" in (copy / "PROVENANCE.md").read_text()
    commands = json.loads((copy / "commands.json").read_text())
    assert [commands[key]["exit"] for key in ("build", "axioms")] == [0, 0]
    assert commands["axioms"]["stdin"] == "import Example\n#print axioms Example.tri_twice\n"

    plan = out / "planner"
    with sqlite3.connect(out / "extracted/graph.sqlite") as graph:
        cone = {r[0] for r in graph.execute("select id from nodes where id=representative and in_cone=1")}
    assert cone == {"Example.tri", "Example.tri_twice", "Example.product_step"}
    with sqlite3.connect(plan / "oplog.sqlite") as log:
        assert sorted(cone) == [r[0] for r in log.execute("select node from oplog order by node")]
    units = json.loads((plan / "units4.json").read_text())
    root, = units["spine_units"]
    assert [r["id"] for r in root["absorbed_members"]] == ["Example.product_step"]
    assert "Example.unrelated" not in json.dumps(units)
    statement = "theorem tri_twice (n : Nat) : 2 * tri n = n * (n + 1)"
    assert json.loads((plan / "spine.json").read_text()) == [{"name": "Example.tri_twice", "statement": statement}]
    assert statement in (plan / root["statement_pack"]).read_text()
    assert "Named premises" in (plan / "statements/premises.lean.txt").read_text()
    assert "induction n with" in (plan / units["slices"][0]["slice"]).read_text()
    assert (plan / "plan4.md").read_text().startswith("# Example.tri_twice planner v4")


def test_checked_release_rejects_placeholder_in_helper(tmp_path):
    project = tmp_path / "project"
    shutil.copytree(FIXTURE, project, ignore=shutil.ignore_patterns(".lake"))
    helper = project / "Example/Basic.lean"
    source = helper.read_text()
    start = source.index("  rw [")
    helper.write_text(source[:start] + "  sorry" + source[source.index("\n", start):])
    out = tmp_path / "plan"
    result = build_plan(project, out, tmp_path / "cache")
    assert result.returncode != 0
    assert "Root axiom check for Example.tri_twice" in result.stderr
    provenance = (out / "project/PROVENANCE.md").read_text()
    assert "Root build: succeeded" in provenance and "Unexpected root axioms: sorryAx" in provenance
    assert "'Example.tri_twice' depends on axioms: [sorryAx]" in (out / "project/root-axioms.log").read_text()


def test_folded_proxy_cycle_and_mutual_block(tmp_path):
    project = FIXTURE.parent / "folded-cycles"
    out = tmp_path / "plan"
    result = build_plan(project, out, tmp_path / "cache", root="Example.root")
    assert result.returncode == 0, result.stderr
    with sqlite3.connect(out / "planner/oplog.sqlite") as db:
        reps = dict(db.execute("select id, representative from nodes where in_cone"))
        assert reps["Example.Box.proxyTypeEquiv"] == reps["Example.Box"]
        assert reps["Example.Forest"] == reps["Example.Tree"]
        assert reps["Example.Tree"] != reps["Example.Box"]
        assert "Example.unrelated" not in reps
        cone = {"Example.Box", "Example.Forest", "Example.Iso", "Example.Iso.toFun", "Example.root"}
        assert set(reps.values()) == cone
        assert [n for n, in db.execute("select node from oplog order by node")] == sorted(cone)
        for layer in ("explicit", "full"):
            measured = {n for n, in db.execute("select node from measures where graph=?", (layer,))}
            assert measured == cone
    units = json.loads((out / "planner/units4.json").read_text())
    assert units["condensed_components"] == {
        "Example.Box": ["Example.Box", "Example.Box.proxyTypeEquiv", "Example.Box.tree", "Example.box_eta"],
    }
    box, = [unit for unit in units["spine_units"] if unit["id"] == "Example.Box"]
    eta, = [m for m in box["condensed_members"] if m["id"] == "Example.box_eta"]
    assert (eta["statement"], eta["proof"]) == (
        "theorem box_eta (b : Box) : Box.mk b.tree = b", "by\n  cases b\n  rfl")
    report = (out / "extracted/report.md").read_text()
    assert "Condensed" in report and "`Example.Box.proxyTypeEquiv`" in report


def test_source_cycle_does_not_pull_proof_into_compiled_cone(tmp_path, monkeypatch):
    from collections import Counter
    from pipeline import build_graph
    from inputs import write_jsonl

    write_jsonl(tmp_path / "modules.jsonl", [{"module": "M", "imports": []}])
    write_jsonl(tmp_path / "nodes.jsonl", [
        dict(name=n, module="M", auxiliary=False, mutual=[], constructor_of=None, kind="theorem")
        for n in ("root", "premise", "outside", "outside_proof")])
    write_jsonl(tmp_path / "edges.jsonl", [
        dict(src_module="M", src="root", dst="premise", part="type"),
        dict(src_module="M", src="outside", dst="outside_proof", part="value")])
    sites = {(a, b, "M"): [[0, 0, 0, 1]] for a, b in
             [("root", "outside"), ("outside", "root")]}
    monkeypatch.setattr("pipeline.read_source_index", lambda *_: ({}, sites, Counter()))
    graph = build_graph(tmp_path, {}, ["root"])
    assert graph["cone"] == {"root", "premise"}
    assert graph["folded_cycles"]["explicit"] == [("outside", "root")]


