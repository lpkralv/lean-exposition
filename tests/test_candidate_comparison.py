"""Check the plan CLI against the owned fixture and a local release collection."""
import json
from pathlib import Path
import os
import shutil
import subprocess
import sys

TOOL = Path(__file__).resolve().parents[1]


def test_candidate_and_release_collection(tmp_path):
    project = tmp_path / "repo" / "subproject"
    shutil.copytree(TOOL / "examples/triangular", project, ignore=shutil.ignore_patterns(".lake"))
    (project / "Example/Earlier.lean").write_text("""import Example.Basic

namespace Example
theorem other (n : Nat) :
    tri n * (tri n + 1) + 2 * (tri n + 1) = (tri n + 1) * (tri n + 2) :=
  product_step (tri n)
end Example
""")
    repo = project.parent
    for args in (["init", "-q"], ["add", "."],
                 ["-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "fixture"]):
        subprocess.run(["git", *args], cwd=repo, check=True)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    state = os.environ | {"XDG_STATE_HOME": str(tmp_path / "state")}

    def plan(root, *options):
        output = subprocess.check_output([TOOL / "scripts/lean-exposition", "plan", "--backend", "codex", "--root", root, *options],
                                         cwd=project, env=state, text=True)
        directory = next(line.removeprefix("Run directory: ") for line in output.splitlines()
                         if line.startswith("Run directory: "))
        return Path(directory) / "build", output

    previous, _ = plan("Example.product_step")
    record = json.loads((previous / "coverage.json").read_text())
    assert record["files"] == {"Example/Basic.lean": [[7, 9]]}
    assert record["revision"] == revision
    assert record["project_subdir"] == "subproject/"

    # This earlier root contains both tri and product_step. The latter also has its own release.
    second, _ = plan("Example.other")
    past = tmp_path / "another.json"
    shutil.copyfile(second / "coverage.json", past)
    assert json.loads(past.read_text())["files"]["Example/Basic.lean"] == [[3, 5], [7, 9]]
    index = tmp_path / "index.json"
    index.write_text(json.dumps({"version": 1, "releases": [
        {"manifest": str(previous / "coverage.json"), "exposition": "Product step", "url": "https://example.org/p"},
        {"manifest": past.name, "exposition": "Another root", "url": "https://example.org/q"},
    ]}))
    build, stdout = plan("Example.tri_twice", "--coverage-index", index)
    coverage = json.loads((build / "coverage.json").read_text())
    assert coverage["files"] == {"Example.lean": [[5, 9]], "Example/Basic.lean": [[3, 5], [7, 9]]}
    assert coverage["missing_ranges"] == 9
    assert coverage["declarations"]["Example.product_step"]["lines"] == [7, 9]
    assert "11 total, 6 shared, 5 new" in stdout
    comparison = json.loads((build / "comparison.json").read_text())
    assert comparison["suggested_interfaces"] == [{"root": "Example.product_step", "module": "Example.Basic",
                                                  "exposition": "Product step", "url": "https://example.org/p"}]
    past.write_text(json.dumps(json.loads(past.read_text()) | {"revision": "0" * 40}))
    output = subprocess.check_output([sys.executable, TOOL / "src/engine/root_coverage.py",
                                      build / "coverage.json", "--coverage-index", index], text=True)
    other, = json.loads(output)
    assert (other["total_lines"], other["shared_lines"], other["new_lines"]) == (11, None, None)
    with (project / "Example.lean").open("a") as stream:
        stream.write("\n-- working tree edit\n")
    dirty, stdout = plan("Example.tri_twice", "--coverage-index", index)
    assert json.loads((dirty / "coverage.json").read_text())["revision"] is None
    assert "11 total, unknown shared, unknown new" in stdout
