"""Run the optional review skill in fresh processes, with no model calls."""

import hashlib
from pathlib import Path
import re
import subprocess
import sys

import pytest


SKILL = Path(__file__).resolve().parents[1] / "skills/review"
CHECK = SKILL / "reader_check.py"


@pytest.fixture
def review(tmp_path):
    def run(*args, blocked=False):
        result = subprocess.run([sys.executable, CHECK, "reader issues", *args], cwd=tmp_path,
                                text=True, capture_output=True, timeout=10)
        assert result.returncode == (1 if blocked else 0), result.stdout + result.stderr
        return result.stderr if blocked else result.stdout

    return run


def test_no_duplicate_panel_or_mismatched_closure(tmp_path, review):
    paper = tmp_path / "draft.md"
    paper.write_text("Proposition")
    sha = hashlib.sha256(paper.read_bytes()).hexdigest()
    assert "Define observable tests" in review("begin", paper, blocked=True)
    assert f"Reserved Initial comparison for {sha}" in review("begin", paper, "--test", "How does P imply Q?")
    assert "Collect the existing reports" in review("begin", paper, blocked=True)
    assert "does not match" in review("finish", "old", "--evidence", "Old review", "--close", "1", blocked=True)
    assert "pending" in review("status")
    assert "complete" in review("finish", sha, "--evidence", "Report A, paragraph 2", "--close", "1")
    assert "- [x] 1. How does P imply Q?" in review("status")
    paper.write_text("Proposition, restyled")
    assert "Stop optional reads" in review("begin", paper, "--change", "Style", blocked=True)


def test_plateau_blocks_dispatch_across_handoff(tmp_path, review):
    paper = tmp_path / "paper.md"
    paper.write_text("First")
    ref = tmp_path / "baseline.md"
    ref.write_text("Baseline")
    begin = ["begin", paper, "--reference", ref]
    review(*begin, "--test", "Derive the cut bound?", "--test", "Identify the retraction?")
    review("finish", hashlib.sha256(b"First").hexdigest(), "--evidence", "First report, p. 3", "--close", "1")
    copy = tmp_path / "renamed.md"
    copy.write_bytes(paper.read_bytes())
    assert "Already reviewed" in review("begin", copy, "--reference", ref, "--change", "Rename", blocked=True)
    paper.write_text("Common pieces")
    assert "original questions" in review(*begin, "--test", "Prefer a shorter title?", blocked=True)
    assert "original questions" in review("begin", paper, "--change", "Drop reference", blocked=True)
    assert "Describe the repair" in review(*begin, blocked=True)
    assert "Open questions: 2" in review(*begin, "--change", "Show scalar contractions")
    digest = hashlib.sha256(paper.read_bytes()).hexdigest()
    assert "only open" in review("finish", digest, "--evidence", "Repeat", "--close", "1", blocked=True)
    assert "parked" in review("finish", digest, "--evidence", "Second report still cannot find the map.")
    paper.write_text("Third candidate")
    assert "closed no original question" in review(*begin, "--change", "Move the map", blocked=True)
    issues = (tmp_path / "reader issues/ISSUES.md").read_text()
    assert "Show scalar contractions" in issues and "First report, p. 3" in issues
    assert "- [ ] 2. Identify the retraction?" in issues and "Second report still" in issues


def test_conflicting_advice_parks_even_with_progress(tmp_path, review):
    paper = tmp_path / "paper.md"
    paper.write_text("Draft")
    review("begin", paper, "--test", "Derive the bound?", "--test", "Explain the order?")
    review("finish", hashlib.sha256(b"Draft").hexdigest(), "--evidence", "A says earlier. B says later.",
           "--close", "1", "--stop", "No evidence decides the order.")
    paper.write_text("Minor edit")
    assert "No evidence decides" in review("begin", paper, "--change", "Moved outline", blocked=True)
    assert "A says earlier. B says later." in review("status")


def test_skill_parked_history_prevents_shell_dispatch(tmp_path):
    park, first, _, _ = re.findall(r"```sh\n(.*?)```", (SKILL / "READER-CHECK.md").read_text(), re.S)
    (tmp_path / "paper.md").write_text("V6")
    (tmp_path / "ref.md").write_text("V4")
    (tmp_path / "ISSUES.md").write_text("Open formal finding")
    env = dict(check=str(CHECK), issues="reader issues", paper="paper.md", reference="ref.md",
               reports_and_attempts="Split decisions on strategy", unresolved_choice_and_what_would_settle_it="Needs a test")
    result = subprocess.run(["sh", "-c", park + first + "touch dispatched"], env=env, cwd=tmp_path,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 1 and "Needs a test" in result.stderr
    assert not (tmp_path / "dispatched").exists()
    assert "Split decisions on strategy" in (tmp_path / "reader issues/ISSUES.md").read_text()
    assert (tmp_path / "ISSUES.md").read_text() == "Open formal finding"


def test_genuine_progress_allows_only_targeted_followup(tmp_path, review):
    paper = tmp_path / "draft.md"
    paper.write_text("Opening")
    review("begin", paper, "--test", "Where is the bound used?", "--test", "How is the common list built?")
    review("finish", hashlib.sha256(b"Opening").hexdigest(), "--evidence", "Both steps missing")
    paper.write_text("Opening with bound")
    assert "Reserved Targeted check" in review("begin", paper, "--change", "Trace bound into proof")
    review("finish", hashlib.sha256(paper.read_bytes()).hexdigest(), "--close", "1", "--evidence", "See lemma 1")
    paper.write_text("Opening with bound and proof")
    assert "Open questions: 2" in review("begin", paper, "--change", "Show common list")
    review("finish", hashlib.sha256(paper.read_bytes()).hexdigest(), "--close", "2", "--evidence", "See lemma 2")
    report = review("status")
    assert "Status: complete" in report
    assert report.count("## Targeted check") == 2
    assert "See lemma 1" in report and "See lemma 2" in report
