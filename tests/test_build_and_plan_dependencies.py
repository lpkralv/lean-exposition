"""Exercise isolated planning with cached Lake dependencies."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest


TOOL = Path(__file__).resolve().parents[1]
FIXTURE = TOOL / "examples/triangular"


@pytest.mark.parametrize("library_src_dir", [".", "lib"], ids=["package-src-dir", "nested-library-src-dir"])
def test_plan_with_cached_dependency_src_dir(tmp_path, library_src_dir):
    project = tmp_path / "original checkout"
    shutil.copytree(FIXTURE, project, ignore=shutil.ignore_patterns(".lake"))
    dependency = project / "local dep"
    source = dependency / "src" / library_src_dir
    source.mkdir(parents=True)
    (dependency / "lakefile.toml").write_text(
        'name = "localDep"\nsrcDir = "src"\n'
        '[[lean_lib]]\nname = "LocalDep"\n'
        f'srcDir = "{library_src_dir}"\n'
    )
    (source / "LocalDep.lean").write_text(
        "theorem LocalDep.two_mul (n : Nat) : 2 * n = n + n := Nat.two_mul n\n"
    )
    lakefile = project / "lakefile.toml"
    with lakefile.open("a") as config:
        config.write('\n[[require]]\nname = "localDep"\npath = "local dep"\n')
    helper = project / "Example/Basic.lean"
    helper.write_text("import LocalDep\n\n" + helper.read_text().replace("Nat.two_mul", "LocalDep.two_mul"))
    subprocess.run(["lake", "update"], cwd=project, check=True)
    subprocess.run(["lake", "build"], cwd=project, check=True)

    output = tmp_path / "plan"
    result = subprocess.run(
        [sys.executable, "-B", TOOL / "src/engine/build_and_plan.py", "--project", project,
         "--module", "Example", "--root", "Example.tri_twice", "--out-dir", output,
         "--cache-dir", tmp_path / "cache", "--checked-release"],
        text=True, capture_output=True,
    )

    assert result.returncode == 0, result.stderr
    log = (output / "project/build.log").read_text()
    assert "Built Example.Basic" in log
    assert "Built LocalDep" not in log
    assert not list((output / "project/.deps").rglob("*.olean"))
    axiom_report = (output / "project/root-axioms.log").read_text().strip()
    assert axiom_report == "'Example.tri_twice' does not depend on any axioms"
    with sqlite3.connect(output / "planner/oplog.sqlite") as db:
        assert db.execute("select node from oplog order by node").fetchall() == [
            ("Example.product_step",), ("Example.tri",), ("Example.tri_twice",),
        ]


def test_unbuilt_packages_follow_selected_imports(tmp_path):
    project = tmp_path / "checkout"
    shutil.copytree(FIXTURE, project, ignore=shutil.ignore_patterns(".lake"))
    dep = project / "tool-package"
    dep.mkdir()
    (dep / "lakefile.toml").write_text('name = "tool"\n[[lean_lib]]\nname = "Tool"\n')
    (dep / "Tool.lean").write_text("import Tool.Basic\n")
    (dep / "Tool").mkdir()
    (dep / "Tool/Basic.lean").write_text("def Tool.one := 1\n")
    with (project / "lakefile.toml").open("a") as config:
        config.write('\n[[require]]\nname = "tool"\npath = "tool-package"\n')
    subprocess.run(["lake", "update"], cwd=project, check=True)
    cli = [TOOL / "scripts/lean-exposition", "plan", "--backend", "codex", "--state-dir", tmp_path / "state",
           "--project", project, "--root", "Example.tri_twice", "--dependency-job-limit", "1"]
    unused = subprocess.run(cli, capture_output=True, text=True)
    assert unused.returncode == 0, unused.stderr
    assert "Example.tri_twice" in unused.stdout
    root = project / "Example.lean"
    root.write_text("import Tool\n" + root.read_text())
    cold = tmp_path / "cold-state"
    cli[cli.index("--state-dir") + 1] = cold
    blocked = subprocess.run(cli, capture_output=True, text=True)
    assert blocked.returncode == 1
    assert "2 module jobs (limit 1)" in blocked.stderr
    assert "--allow-dependency-build" in blocked.stderr
    assert not (cold / "extractors").exists()
    allowed = subprocess.run([*cli, "--allow-dependency-build"], capture_output=True, text=True)
    assert allowed.returncode == 0, allowed.stderr
    assert not (dep / ".lake/build").exists()


def test_preflight_checks_state_volume_even_with_permission(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(TOOL / "src/engine"))
    from build_and_plan import build_and_plan

    project = tmp_path / "checkout"
    shutil.copytree(FIXTURE, project, ignore=shutil.ignore_patterns(".lake"))
    state = tmp_path / "state"
    usage = shutil.disk_usage(tmp_path)

    def space(directory):
        assert directory == state / "project"
        return usage._replace(free=1100 * 1024**2)

    monkeypatch.setattr(shutil, "disk_usage", space)
    with pytest.raises(ValueError, match=r"estimated build 640 MiB plus 512 MiB reserve"):
        build_and_plan(project, "Example", "Example.tri_twice", state, cache=tmp_path / "cache",
                       allow_dependency_build=True)
    assert not (state / "project/build.log").exists()
    assert not (tmp_path / "cache").exists()


def test_git_revision_refused_before_reuse(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(TOOL / "src/engine"))
    from build_and_plan import verify_revisions

    package = tmp_path / ".lake/packages/local"
    package.mkdir(parents=True)
    git = ["git", "-C", package, "-c", "user.name=Fixture", "-c", "user.email=test@example.com"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "commit", "--allow-empty", "-qm", "locked"], check=True)
    rev = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
    (tmp_path / "lake-manifest.json").write_text(json.dumps(
        {"packages": [{"name": "local", "rev": rev, "type": "git"}]}))
    verify_revisions(tmp_path)
    subprocess.run([*git, "commit", "--allow-empty", "-qm", "different"], check=True)
    with pytest.raises(ValueError, match=f"revision mismatch for local.*{rev}"):
        verify_revisions(tmp_path)


def test_stale_dependency_with_newer_artifacts(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(TOOL / "src/engine"))
    from build_and_plan import build_and_plan

    project = tmp_path / "checkout"
    shutil.copytree(FIXTURE, project, ignore=shutil.ignore_patterns(".lake"))
    dep = project / "local-package"
    dep.mkdir()
    (dep / "lakefile.toml").write_text('name = "dep"\n[[lean_lib]]\nname = "Dep"\n')
    src = dep / "Dep.lean"
    src.write_text("def Dep.value := 1\n")
    with (project / "lakefile.toml").open("a") as config:
        config.write('\n[[require]]\nname = "dep"\npath = "local-package"\n')
    root = project / "Example.lean"
    root.write_text("import Dep\n" + root.read_text())
    subprocess.run(["lake", "update"], cwd=project, check=True)
    subprocess.run(["lake", "build", "+Dep"], cwd=project, check=True)
    artifact = dep / ".lake/build/lib/lean/Dep.olean"
    before = artifact.stat().st_mtime_ns
    src.write_text("def Dep.value := 2\n")
    os.utime(src, ns=(before - 1000000, before - 1000000))
    with pytest.raises(ValueError, match="Dependency trace check failed"):
        build_and_plan(project, "Example", "Example.tri_twice", tmp_path / "out",
                       cache=tmp_path / "cache", allow_dependency_build=True)
    assert artifact.stat().st_mtime_ns == before
    assert not list(dep.rglob("*.nobuild"))
    assert not (tmp_path / "cache").exists()


def test_space_rechecked_before_extraction(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(TOOL / "src/engine"))
    import build_and_plan

    project = tmp_path / "checkout"
    shutil.copytree(FIXTURE, project, ignore=shutil.ignore_patterns(".lake"))
    usage = shutil.disk_usage(tmp_path)

    def extractor_ready(*args):
        monkeypatch.setattr(shutil, "disk_usage", lambda d: usage._replace(free=520 * 1024**2))
        return tmp_path / "extract"

    monkeypatch.setattr(build_and_plan, "cached_extractor", extractor_ready)
    with pytest.raises(ValueError, match="estimated build 64 MiB"):
        build_and_plan.build_and_plan(project, "Example", "Example.tri_twice", tmp_path / "out",
                                      cache=tmp_path / "cache")
    assert not (tmp_path / "out/extracted").exists()


def test_state_directory_precedence(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(TOOL / "src/engine"))
    from portable_cli import state_directory

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("LEAN_EXPOSITION_STATE", str(tmp_path / "env"))
    assert state_directory() == tmp_path / "env"
    assert state_directory(tmp_path / "flag") == tmp_path / "flag"


def test_build_stops_if_free_space_drops(tmp_path, monkeypatch):
    from build_space import run_build

    usage = shutil.disk_usage(tmp_path)
    readings = iter([usage._replace(free=1024**3), usage._replace(free=0)])
    monkeypatch.setattr(shutil, "disk_usage", lambda directory: next(readings))
    worker = "from pathlib import Path; import time; time.sleep(2); Path('finished').touch()"
    with (tmp_path / "build.log").open("w") as log, pytest.raises(ValueError, match="Stopped build"):
        run_build([sys.executable, "-c", worker], tmp_path, log)
    assert not (tmp_path / "finished").exists()
