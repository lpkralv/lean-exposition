"""Offline skill-discovery prompts, a planted approval write, and an unsigned release."""

import hashlib
import json
import os
import re
import subprocess

import pytest

from test_portable_cli import TOOL
from test_release_review import plan_review_run


# As in the fresh-session discovery test, vocabulary overlap is a local proxy
# for skill selection. Keep the original prompts here for semantic evaluation.
@pytest.mark.parametrize(("prompt", "expected"), [
    ("Explain the proof of this Lean theorem for our seminar.", "explain"),
    ("Estimate the cost of writing up this lemma before I choose it.", "explain"),
    ("Explain this Python exception to me.", None),
    ("Resume the release review of the existing exposition.", "review"),
    ("Resolve the mathematical findings on my revision.", "review"),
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


@pytest.mark.parametrize("tool", ["Write", "Edit"])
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
    cli, run = plan_review_run(tmp_path, monkeypatch, mixed_external=True, legacy=False)
    manuscript = tmp_path / "paper.md"
    manuscript.write_text("# Twice the triangular sum\n\n## About this document\n\nGraduate seminar notes.\n")
    cli("review", run.name, "--call-cap", "40", "--manuscript", manuscript, NO_FINDINGS="1")
    disposition = json.loads((run / "release-review/current.json").read_bytes())
    assert disposition["status"] == "ready for owner"
    skill = (TOOL / "skills/package/SKILL.md").read_text()
    examples = [line.strip() for block in re.findall(r"```sh\n(.*?)```", skill, re.S)
                for line in block.splitlines() if re.search(r'\bexport\s+"?\$run_id', line)]
    reading, release = examples
    env = os.environ | dict(LX=str(TOOL / "bin/lean-exposition"), run_id=run.name, version="1",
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
    import pty
    master, slave = pty.openpty()
    try:
        for entered, expected in [("wrong", 1), (disposition_digest[:12], 0)]:
            with subprocess.Popen([env["LX"], *approval, "--disposition-sha256", disposition_digest],
                    cwd=tmp_path, env={k:v for k,v in env.items() if k not in ("CODEX_THREAD_ID","CLAUDECODE","LEAN_EXPOSITION_AGENT")},
                    stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                os.write(master, (entered + "\n").encode())
                stdout, stderr = proc.communicate(timeout=30)
                assert proc.returncode == expected, (stdout, stderr)
                assert disposition_digest[:12].encode() in stdout
    finally:
        os.close(master)
        os.close(slave)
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
