"""Exercise the portable Pass A CLI with a real Lean build and a clean tool copy."""

from hashlib import sha256
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess

import pytest

TOOL = Path(__file__).resolve().parent
FIXTURE = TOOL / "pipeline/fixtures/triangular"


def snapshot(tree):
    return {p.relative_to(tree): (sha256(p.read_bytes()).digest() if p.is_file() else None)
            for p in tree.rglob("*")}


@pytest.fixture(scope="module")
def installed(tmp_path_factory):
    workspace = tmp_path_factory.mktemp("pass A")
    tool = workspace / "installed tool"
    tool.mkdir()
    for name in ("run.sh", "pass_a.py", "build_space.py", "extractor_cache.py", "pipeline.py", "graph.py",
                 "inputs.py", "storage.py", "report.py"):
        shutil.copy2(TOOL / name, tool)
    shutil.copytree(TOOL / "extract", tool / "extract", ignore=shutil.ignore_patterns(".lake"))
    project = workspace / "built project"
    shutil.copytree(FIXTURE, project, ignore=shutil.ignore_patterns(".lake"))
    subprocess.run(["lake", "build"], cwd=project, check=True)
    return tool, project, workspace / "user cache"


def invoke(tool, project, cache, output, *paths):
    return subprocess.run(
        [tool / "run.sh", "--project", project, "--library", "Example", "--root",
         "Example.tri_twice", "--out-dir", output, *paths],
        env={**os.environ, "XDG_CACHE_HOME": str(cache)}, capture_output=True, text=True,
    )


def test_graph_with_spaces_and_no_input_writes(installed, tmp_path):
    tool, project, cache = installed
    before = snapshot(project), snapshot(tool)
    output = tmp_path / "graph"
    result = invoke(tool, project, cache, output)
    assert result.returncode == 0, result.stderr
    with sqlite3.connect(output / "graph.sqlite") as db:
        assert db.execute("select node from roots").fetchall() == [("Example.tri_twice",)]
        assert dict(db.execute("select distinct representative, in_cone from nodes")) == {
            "Example.tri_twice": 1, "Example.tri": 1, "Example.product_step": 1,
            "Example.unrelated": 0,
        }
        assert db.execute("select graph from edges where stage='folded' and "
                          "src='Example.tri_twice' and dst='Example.product_step' "
                          "order by graph").fetchall() == [("explicit",), ("full",)]
        assert db.execute("select source from modules where name='Example.Basic'").fetchone() == (
            "Example/Basic.lean",)
    assert list(cache.rglob("extract"))
    assert (snapshot(project), snapshot(tool)) == before


def test_external_build_and_separate_source_root(installed, tmp_path):
    tool, built, cache = installed
    project = tmp_path / "source project"
    shutil.copytree(FIXTURE, project / "src", ignore=shutil.ignore_patterns(".lake"))
    shutil.copy2(built / "lean-toolchain", project)
    output = tmp_path / "output"
    result = invoke(tool, project, cache, output, "--source-root", "src",
                    "--build-root", built / ".lake/build/lib/lean")
    assert result.returncode == 0, result.stderr
    with sqlite3.connect(output / "graph.sqlite") as db:
        source, compiled = db.execute("select source, olean from modules where name='Example'").fetchone()
    assert source == "src/Example.lean"
    assert (project / compiled).resolve() == built / ".lake/build/lib/lean/Example.olean"


@pytest.mark.parametrize("suffix", [".olean", ".ilean"])
def test_missing_evidence_names_file_and_recovery(installed, tmp_path, suffix):
    tool, project, cache = installed
    compiled = tmp_path / "compiled"
    shutil.copytree(project / ".lake/build/lib/lean", compiled)
    missing = compiled / ("Example/Basic" + suffix)
    missing.unlink()
    result = invoke(tool, project, cache, tmp_path / "output", "--build-root", compiled)
    assert result.returncode != 0
    assert str(missing) in result.stderr
    assert "lake build" in result.stderr


def test_different_compiler_for_existing_build(installed, tmp_path):
    tool, built, cache = installed
    other_pin = "leanprover/lean4:v4.34.1"
    installed_pins = subprocess.check_output(["elan", "toolchain", "list"], text=True)
    if other_pin not in installed_pins.split():
        pytest.skip(f"Second compiler {other_pin} is needed for the cross-version check")
    project = tmp_path / "repinned project"
    shutil.copytree(FIXTURE, project, ignore=shutil.ignore_patterns(".lake"))
    (project / "lean-toolchain").write_text(other_pin + "\n")
    output = tmp_path / "output"
    result = invoke(tool, project, cache, output, "--build-root", built / ".lake/build/lib/lean")
    assert result.returncode != 0
    assert "incompatible header" in result.stderr
    assert "lake build" in result.stderr
    assert str(project / "lean-toolchain") in result.stderr
    assert not (output / "graph.sqlite").exists()
