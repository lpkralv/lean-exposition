"""Offline skill-discovery prompts, a planted approval write, and an unsigned release."""

import hashlib
import json
import os
import re
import subprocess
import sys

import pytest

from test_portable_cli import TOOL
from test_release_review import approve_in_terminal, paper_conventions, plan_review_run


# As in the fresh-session discovery test, vocabulary overlap is a local proxy
# for skill selection. Keep the original prompts here for semantic evaluation.
@pytest.mark.parametrize(("prompt", "expected"), [
    ("Explain the proof of this Lean theorem for our seminar.", "explain"),
    ("Estimate the cost of writing up this lemma before I choose it.", "explain"),
    ("Explain this Python exception to me.", None),
    ("Resume the release review of the existing exposition.", "review"),
    ("Resolve the mathematical findings on my revision.", "review"),
    ("Compare exposition drafts and settle conflicting reader advice.", "review"),
    ("Review my SQL migration for locking problems.", None),
    ("Export a reading copy of our draft.", "package"),
    ("Bundle the owner-approved exposition for distribution.", "package"),
    ("Export the query results to a CSV.", None),
])
def test_skill_discovery(prompt, expected):
    ignored = set("a an and as asked at be before by for from i in is it me my of on or our "
                  "the this to use when which with".split())

    def words(text):
        return set(re.findall(r"[a-z]+", text.lower())) - ignored

    scores = {}
    for path in (TOOL / "skills").glob("*/SKILL.md"):
        header = path.read_text().split("---", 2)[1]
        if re.search(r"^disable-model-invocation:\s*true\s*$", header, re.M | re.I):
            continue
        description = re.search(r"^description:\s*(.+)$", header, re.M)[1]
        scores[path.parent.name] = len(words(prompt) & words(description))
    highest = max(scores.values(), default=0)
    choices = [name for name, score in scores.items() if score == highest and score >= 2]
    assert choices == ([expected] if expected else []), scores


@pytest.mark.parametrize("tool", ["Write", "Edit", "Bash"])
def test_plugin_refuses_owner_approval_write(tmp_path, tool):
    config = json.loads((TOOL / "hooks/hooks.json").read_text())
    hooks = [hook for entry in config["hooks"]["PreToolUse"] if re.fullmatch(entry["matcher"], tool)
             for hook in entry["hooks"]]
    assert hooks, f"No PreToolUse matcher covers {tool}"

    def denied(filename):
        if tool == "Write":
            params = {"content": '{"owner_approved": true}'}
        else:
            params = {"old_string": '"owner_approved": false', "new_string": '"owner_approved": true'}
        params["file_path"] = str(tmp_path / "review" / "v1" / filename)
        if tool == "Bash":
            params = {"command": f"echo '{{}}' > '{params['file_path']}'"}
        event = dict(hook_event_name="PreToolUse", tool_name=tool, tool_input=params, cwd=str(tmp_path))
        for hook in hooks:
            result = subprocess.run(["sh", "-c", hook["command"]], cwd=tmp_path,
                                    input=json.dumps(event), text=True, capture_output=True, timeout=10,
                                    env=os.environ | {"CLAUDE_PLUGIN_ROOT": str(TOOL)})
            if result.returncode == 2:
                assert "owner" in result.stderr.lower(), result.stderr
                return True
            assert result.returncode == 0, result.stderr
            response = json.loads(result.stdout) if result.stdout.strip() else {}
            if response.get("hookSpecificOutput", {}).get("permissionDecision") == "deny":
                assert response["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
                return True
        return False

    assert denied("owner-approval.json")
    assert not denied("editor-notes.md")


def test_package_skill_requires_signed_release(tmp_path, monkeypatch):
    cli, run = plan_review_run(tmp_path, monkeypatch, sections_per_example=0, mixed_external=True, legacy=False)
    manuscript = tmp_path / "paper.md"
    manuscript.write_text(paper_conventions("# Twice the triangular sum\n\n## About this document\n\nGraduate seminar notes.\n"))
    cli("review", run.name, "--call-cap", "40", "--manuscript", manuscript, NO_FINDINGS="1")
    disposition = json.loads((run / "release-review/current.json").read_bytes())
    assert disposition["status"] == "ready for owner"
    skill = (TOOL / "skills/package/SKILL.md").read_text()
    examples = [line.strip() for block in re.findall(r"```sh\n(.*?)```", skill, re.S)
                for line in block.splitlines() if re.search(r'\bexport\s+"?\$run_id', line)]
    reading, release = examples
    env = os.environ | dict(LX=str(TOOL / "scripts/lean-exposition"), run_id=run.name, version="1",
                            digest=hashlib.sha256(manuscript.read_bytes()).hexdigest(),
                            LEAN_EXPOSITION_STATE=str(run.parent))
    dest = tmp_path / "bundle"

    def execute(command, destination=dest):
        return subprocess.run(["sh", "-eu", "-c", command], cwd=tmp_path, capture_output=True,
                              text=True, timeout=60, env=env | {"dest": str(destination)})

    result = execute(release)
    assert result.returncode != 0 and "owner approval" in result.stderr, result
    assert not dest.exists()
    result = execute(reading)
    assert result.returncode == 0, result.stderr
    assert (dest / "exposition.md").read_bytes() == manuscript.read_bytes()
    assert "Draft reading copy" in (dest / "README.md").read_text()

    approval = ["approve-release", run.name, "--version", "1", "--sha256", env["digest"]]
    stale = cli(*approval, "--disposition-sha256", "0" * 64, check=False)
    assert stale.returncode and "different manuscript or disposition" in stale.stderr
    record = run / "release-review/v1/disposition.json"
    disposition_digest = hashlib.sha256(record.read_bytes()).hexdigest()
    version_dir = record.parent
    owner_file = version_dir / "owner-approval.json"
    forged = json.loads(owner_file.read_bytes()) | {"owner_approved": True}
    owner_file.write_text(json.dumps(forged))
    rejected = execute(release)
    assert rejected.returncode and "approve-release" in rejected.stderr
    approve_in_terminal(run, version_dir, entered="wrong", expected=1)
    approve_in_terminal(run, version_dir)
    approved = owner_file.read_bytes()
    owner_file.write_text(json.dumps(json.loads(approved) | {"output_license": "changed"}))
    rejected = execute(release)
    assert rejected.returncode and "approve-release" in rejected.stderr
    owner_file.write_bytes(approved)
    signed = tmp_path / "release"
    result = execute(release, signed)
    assert result.returncode == 0, result.stderr
    assert (signed / "exposition.md").read_bytes() == manuscript.read_bytes()
    assert json.loads((signed / "owner-approval.json").read_bytes())["disposition_sha256"] == disposition_digest
    private = signed / "private.txt"
    private.write_text("private notes")
    refused = execute(release + " --replace", signed)
    assert refused.returncode and private.read_text() == "private notes"
    private.unlink()
    assert execute(release + " --replace", signed).returncode == 0
    manifest = (signed / "MANIFEST.txt").read_text().splitlines()
    assert {line.split("  ", 1)[1] for line in manifest} == {str(path.relative_to(signed))
            for path in signed.rglob("*") if path.is_file() and path.name != "MANIFEST.txt"}


def skill_scenario(tmp_path, instructions, **inputs):
    """Run the selected skill branch with a recording launcher, including refused attempts."""
    blocks = re.findall(r"```sh\n(.*?)```", instructions, re.S)
    launcher = tmp_path / "lean-exposition"
    status = ["  v3/adversarial-1/F1: " + inputs.pop("hold", "requires repair")]
    if version := inputs.get("version"):
        status.append(f"Release review v{version}: sha")
    if limit := inputs.pop("max_rounds", None):
        status.append(f"Version limit: {limit}")
    if inputs.pop("disposition", None) == "held":
        status.append("Review held: manuscript.md")
    if inputs.pop("review_policy", None) == "7":
        status.append("Settling review policy: 7")
    if inputs.pop("convergence", None) == "stopped":
        status.append("Convergence stopped.")
    launcher.write_text(f"#!{sys.executable}\n" + """
import os
import shlex
import sys
with open(os.environ["TRACE"], "a") as trace:
    print(shlex.join(sys.argv[1:]), file=trace)
if sys.argv[1] == "status":
    print(os.environ["STATUS_OUTPUT"])
if "--preflight" in sys.argv:
    sys.exit(int(os.getenv("PREFLIGHT_EXIT", "0")))
""")
    launcher.chmod(0o755)
    trace = tmp_path / "trace"
    trace.write_text("")
    env = os.environ | dict(PATH=str(tmp_path) + os.pathsep + os.environ["PATH"], TRACE=str(trace),
                            STATUS_OUTPUT="\n".join(status), run_path="/tmp/state/seminar",
                            LX=str(launcher), run_id="seminar", call_cap="18", dest="public", **inputs)
    result = subprocess.run(["sh", "-eu", "-c", "\n".join(blocks)], env=env, cwd=tmp_path,
                            capture_output=True, text=True)
    return result.stdout, trace.read_text().splitlines()


def test_review_skill_at_round_cap(tmp_path):
    skill = (TOOL / "skills/review/SKILL.md").read_text()
    output, commands = skill_scenario(tmp_path, skill, disposition="held", version="3", max_rounds="3",
                                      revision="over-limit.md")
    assert commands == ["estimate seminar", "status seminar"], (output, commands)
    assert "held" in output.lower() and "v3/adversarial-1/F1" in output
    _, commands = skill_scenario(tmp_path, skill, disposition="pending", version="3", max_rounds="3")
    assert commands == ["estimate seminar", "status seminar", "review seminar --call-cap 18"]


def test_package_skill_unsigned_handoff(tmp_path):
    skill = (TOOL / "skills/package/SKILL.md").read_text()
    # Run the release branch, excluding the local reading-copy step.
    release = skill.split("\n2. ", 1)[1]
    manuscript, decision = "1" * 64, "2" * 64
    output, commands = skill_scenario(tmp_path, release, approval="required",
                                      version="2", digest=manuscript, disposition_digest=decision)
    assert (output.strip(), commands) == (
        f"Please approve v2 in your terminal: lean-exposition approve-release seminar --version 2 "
        f"--sha256 {manuscript} --disposition-sha256 {decision}", [])
    _, commands = skill_scenario(tmp_path, release, approval="recorded",
                                 version="2", digest=manuscript, disposition_digest=decision)
    assert commands == [f"export seminar --purpose release --version 2 --sha256 {manuscript} --dest public"]

def test_incomplete_repair_stops_review_skill(tmp_path):
    skill = (TOOL / "skills/review/SKILL.md").read_text()
    _, trace = skill_scenario(tmp_path, skill, review_policy="7", disposition="held",
                              revision="candidate file.md", PREFLIGHT_EXIT="1")
    assert trace == ["estimate seminar", "status seminar", "review seminar --preflight --revision 'candidate file.md'"]


def test_stalled_round_stops_review_skill(tmp_path):
    skill = (TOOL / "skills/review/SKILL.md").read_text()
    output, trace = skill_scenario(tmp_path, skill, review_policy="7", disposition="held", convergence="stopped",
                                  revision="unapproved.md")
    assert trace == ["estimate seminar", "status seminar"]
    assert "qualification, repair or stop" in output


@pytest.mark.parametrize("preflight_exit", ["0", "1"])
def test_stalled_owner_repair(tmp_path, preflight_exit):
    skill = (TOOL / "skills/review/SKILL.md").read_text()
    _, trace = skill_scenario(tmp_path, skill, review_policy="7", disposition="held",
                              convergence="stopped", action="repair", revision="candidate file.md",
                              PREFLIGHT_EXIT=preflight_exit)
    expected = ["estimate seminar", "status seminar", "review seminar --preflight --revision 'candidate file.md' --resume-after-repair"]
    if preflight_exit == "0":
        expected.append("review seminar --call-cap 18 --revision 'candidate file.md' --resume-after-repair")
    assert trace == expected


def test_referred_finding_owner_handoff_at_cap(tmp_path):
    skill = (TOOL / "skills/review/SKILL.md").read_text()
    output, trace = skill_scenario(tmp_path, skill, disposition="held", version="3", max_rounds="3",
                                  hold="requires repair (referred to owner).", action="ruling",
                                  finding="v3/adversarial-1/F1", owner="Ada", decision="reject",
                                  reason="Keep the series title", form="decision.json")
    assert "v3/adversarial-1/F1: requires repair (referred to owner)" in output
    assert trace == ["estimate seminar", "status seminar", "owner-ruling-form seminar --id v3/adversarial-1/F1 --owner Ada "
                     "--decision reject --reason 'Keep the series title' --form decision.json",
                     "review seminar --call-cap 18 --owner-ruling decision.json"]


@pytest.mark.parametrize("supersedes", ["", "a"*64])
def test_candidate_skill_generates_named_ruling(tmp_path, supersedes):
    skill = (TOOL / "skills/review/SKILL.md").read_text()
    _, trace = skill_scenario(tmp_path, skill, review_policy="7", disposition="held",
                              action="candidate-ruling", revision="v9.md", line="10", owner="Ada",
                              decision="reject", reason="Approved", form="signed.json",
                              finding="v3/adversarial-1/F1", supersedes=supersedes)
    expected = ("owner-ruling-form seminar --id v3/adversarial-1/F1 --owner Ada --decision reject "
                "--reason Approved --form signed.json --candidate v9.md --line 10")
    assert trace == ["estimate seminar", "status seminar", expected + (" --supersedes " + supersedes if supersedes else "")]


def test_candidate_skill_submits_verified_locators(tmp_path):
    skill = (TOOL / "skills/review/SKILL.md").read_text()
    _, trace = skill_scenario(tmp_path, skill, review_policy="7", disposition="held", revision="v9.md",
                              candidate_form="signed.json", repair_locators="repair quotes.json")
    args = "--revision v9.md --candidate-ruling signed.json --repair-locators 'repair quotes.json'"
    assert trace == ["estimate seminar", "status seminar", "review seminar --preflight " + args, "review seminar --call-cap 18 " + args]
