"""Exercise the survey command with small Pass A databases."""

import json
from pathlib import Path
import sqlite3
import subprocess

import pytest

from storage import SCHEMA


CLI = Path(__file__).resolve().parents[1] / "scripts/lean-exposition"


def graph(tmp_path, declarations, edges):
    """Each declaration supplies its name, module, kind, and indexed length."""
    database = tmp_path / "graph.sqlite"
    with sqlite3.connect(database) as db:
        db.executescript(SCHEMA)
        positions = {}
        for name, module, kind, lines in declarations:
            if module not in positions:
                db.execute("INSERT INTO modules VALUES (?, ?, NULL, NULL, '[]')",
                           (module, module.replace(".", "/") + ".lean"))
                positions[module] = 0
            start = positions[module]
            position = json.dumps([start, 0, start + lines, 0]) if lines is not None else None
            positions[module] += (lines or 0) + 1
            db.execute("INSERT INTO nodes VALUES (?, ?, ?, ?, 0, 0, NULL, NULL, NULL, '[]', "
                       "?, 0, 0, ?, ?)", (name, name, module, kind, name, position, lines))
        for source, destination in edges:
            for stage in ("raw", "folded"):
                db.execute("INSERT INTO edges VALUES (?, 'full', ?, ?, 'value', 0, 1)",
                           (stage, source, destination))
    return database


def invoke(tmp_path, *args):
    return subprocess.run([CLI, "survey", "--out-dir", tmp_path / "report", *args],
                          capture_output=True, text=True, timeout=90)


def survey(tmp_path, declarations, edges, *args):
    database = graph(tmp_path, declarations, edges)
    result = invoke(tmp_path, "--database", database, *args)
    assert result.returncode == 0, result.stdout + result.stderr
    report = tmp_path / "report"
    return json.loads((report / "survey.json").read_text()), (report / "survey.md").read_text()


def test_shared_support_does_not_put_flat_lower_on_the_road(tmp_path):
    data, markdown = survey(tmp_path, [
        ("headline", "Solution", "theorem", 5),
        ("flat_rate", "Proof", "theorem", 10),
        ("flat_lower", "Proof", "theorem", 7),
        ("common", "Proof", "definition", 30),
    ], [("headline", "flat_rate"), ("flat_rate", "common"), ("flat_lower", "common")],
        "--headline", "headline", "--target", "flat_lower", "--target", "flat_rate")
    assert data["off_road"] == [
        {"theorem": "flat_lower", "on_road": False, "nearest_on_road": "flat_rate",
         "shared_source_lines": 30}
    ]
    lower, rate = data["targets"]
    assert (lower["on_road"], lower["own_lines"]) == (False, 7)
    assert not {"dominated_lines", "share", "reason"} & lower.keys()
    assert (rate["paths"], rate["dominated_lines"], rate["own_lines"]) == (
        {"headline": ["headline", "flat_rate"]}, 40, 10)
    assert data["ranked"][0]["folded_theorems"] == ["flat_rate"]
    assert "30 shared supporting lines" in markdown
    assert "This survey does not judge whether the mathematics is new." in markdown


def test_off_road_lemma_user_does_not_change_folding_or_branch_listing(tmp_path):
    data, markdown = survey(tmp_path, [
        ("headline", "Solution", "theorem", 5),
        ("main", "Proof", "theorem", 5),
        ("branch", "Proof", "theorem", 10),
        ("lemma", "Proof", "definition", 40),
        ("side", "Proof", "theorem", 15),
    ], [("headline", "main"), ("headline", "branch"), ("main", "lemma"), ("side", "lemma")],
        "--headline", "headline", "--target", "main")
    assert data["road_source_lines"] == 60
    assert [(row["theorem"], row["folded_theorems"]) for row in data["ranked"]] == [
        ("headline", ["main"]), ("branch", []),
    ]
    main, = data["targets"]
    assert (main["dominated_lines"], main["share"]) == (45, 0.75)
    assert "45 of 60 indexed lines on the road (75.0%)" in markdown
    assert "Separate branches start at branch." in data["ranked"][0]["reason"]


def test_headline_used_by_another_headline_stays_a_separate_root(tmp_path):
    data, _ = survey(tmp_path, [
        ("outer", "Solution", "theorem", 3),
        ("inner", "Solution", "theorem", 4),
        ("shared", "Proof", "definition", 20),
        ("inner_support", "Proof", "definition", 10),
    ], [("outer", "inner"), ("outer", "shared"), ("inner", "shared"), ("inner", "inner_support")],
        "--headline", "outer", "--headline", "inner")
    assert data["road_source_lines"] == 37
    assert [(row["theorem"], row["dominated_lines"], row["folded_theorems"])
            for row in data["ranked"]] == [("inner", 14, []), ("outer", 3, [])]
    assert data["ranked"][0]["paths"] == {"outer": ["outer", "inner"], "inner": ["inner"]}


def test_multiple_headlines_have_paths_through_definitions(tmp_path):
    data, _ = survey(tmp_path, [
        ("first", "Proof", "theorem", 20),
        ("second", "Proof", "theorem", 22),
        ("bridge", "Proof", "definition", 2),
        ("shared", "Proof", "theorem", 7),
        ("no_range", "Proof", "theorem", None),
    ], [("first", "bridge"), ("bridge", "shared"), ("second", "shared"), ("first", "no_range")],
        "--headline", "first", "--headline", "second", "--target", "shared", "--target", "no_range")
    assert data["headlines"] == ["first", "second"]
    assert [row["theorem"] for row in data["ranked"]] == ["second", "first", "shared", "no_range"]
    shared, no_range = data["targets"]
    assert shared["paths"] == {"first": ["first", "bridge", "shared"], "second": ["second", "shared"]}
    assert (no_range["paths"], no_range["own_lines"], no_range["dominated_lines"]) == (
        {"first": ["first", "no_range"]}, None, 0)


def test_guess_prefers_solution_and_excludes_theorem_used_by_definition(tmp_path):
    data, markdown = survey(tmp_path, [
        ("alphabetically_first", "Basic", "theorem", 4),
        ("solution", "Project.Solution", "theorem", 3),
        ("used", "Basic", "theorem", 2),
        ("uses_it", "Basic", "definition", 1),
    ], [("uses_it", "used")])
    assert data["guessed_headlines"] is True
    assert data["headlines"] == ["solution", "alphabetically_first"]
    assert data["off_road"] == [
        {"theorem": "used", "on_road": False, "nearest_on_road": None, "shared_source_lines": 0}
    ]
    assert "Guessed headlines (2)" in markdown


@pytest.mark.parametrize(("child", "threshold", "expected"), [
    (79, "0.8", [("parent", []), ("step", []), ("branch", [])]),
    (80, "0.8", [("parent", ["step"]), ("branch", [])]),
    (80, "0.81", [("parent", []), ("step", []), ("branch", [])]),
])
def test_fold_threshold_applies_to_support_beneath_parent(tmp_path, child, threshold, expected):
    data, _ = survey(tmp_path, [
        ("parent", "Solution", "theorem", 45),
        ("step", "Proof", "theorem", child),
        ("branch", "Proof", "theorem", 100 - child),
    ], [("parent", "step"), ("parent", "branch")], "--headline", "parent",
        "--fold-threshold", threshold)
    assert [(row["theorem"], row["folded_theorems"]) for row in data["ranked"]] == expected
    assert data["ranked"][0]["dominated_lines"] == 145


def test_missing_headline_names_the_theorem(tmp_path):
    database = graph(tmp_path, [("present", "Solution", "theorem", 3)], [])
    result = invoke(tmp_path, "--database", database, "--headline", "missing")
    assert result.returncode == 1
    assert "No headline theorem named 'missing' in the compiled graph" in result.stderr


def test_report_follows_output_alias_and_reads_docstring(tmp_path):
    database = graph(tmp_path, [("present", "Solution", "theorem", 2)], [])
    (tmp_path / "Solution.lean").write_text(
        "/-- An indexed comment with /- nested text -/ inside. -/\n"
        "theorem present : True := trivial\n"
    )
    destination = tmp_path / "destination"
    destination.mkdir()
    (tmp_path / "report").symlink_to(destination, target_is_directory=True)
    result = invoke(tmp_path, "--database", database, "--headline", "present")
    assert result.returncode == 0, result.stdout + result.stderr
    data = json.loads((destination / "survey.json").read_text())
    assert data["ranked"][0]["docstring"] == "An indexed comment with /- nested text -/ inside."
    assert "An indexed comment with /- nested text -/ inside." in (
        destination / "survey.md").read_text()


def test_unbuilt_project_names_the_missing_artifact(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "lakefile.toml").write_text('name = "fixture"\n[[lean_lib]]\nname = "Example"\n')
    (project / "Example.lean").write_text("theorem present : True := trivial\n")
    result = invoke(tmp_path, "--project", project)
    assert result.returncode == 1
    assert f"Missing {project / '.lake/build/lib/lean/Example.olean'} for Example." in result.stderr
