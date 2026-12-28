"""Reply validation preserves the usable part of a paid response."""

import json
from types import SimpleNamespace

import pytest

from layout_stage import verify_layout
from model_config import Model
from release_review import collect_one
from repair_batches import Batch, salvage_batch
from run_pipeline import Job, PipelineError
from text_match import AnchorResolver


def test_reader_collects_renumbered_findings_and_keeps_their_contents(tmp_path):
    folder = tmp_path / "cold_read-1"
    folder.mkdir()
    job = Job("release-review", folder, folder, "", Model("claude", "opus", "high", "claude"),
              False, (), (), grader=folder.name)
    manuscript = "The recurrence expands into a finite sum in each dimension."
    state = dict(manuscript_sha256="proof-digest", findings_format=2, scope_text=manuscript,
                 slots={folder.name: dict(role="cold_read")})
    attempts = SimpleNamespace(path=tmp_path / "attempts.sqlite", retry_validation=True)
    report = (f"**Recommendation:** Revise.\nReader assessment: A new reader can identify the "
              f"purpose of the recurrence here.\nPassage: {manuscript}\n\n"
              "F3: Explain the induction base case.\n- Include the empty sum.\n"
              "F8: Identify the ambient field.")
    collect_one(job, tmp_path, state, attempts, None, allow_repair=False, saved_report=report)
    assert (folder / "report.md").read_text().endswith(
        "F1: Explain the induction base case. - Include the empty sum.\nF2: Identify the ambient field.\n")
    assert state["slots"][folder.name] == {"role": "cold_read"}
    row, = [json.loads(line) for line in (tmp_path / "validation-decisions.jsonl").read_text().splitlines()]
    assert (row["severity"], row["calls"], row["action"]) == ("cosmetic", 0, "recovered locally")


def test_layout_allows_ten_percent_word_overshoot(tmp_path):
    body = "# Paper\n\n" + "one two three four five six seven eight nine ten eleven\n"
    verify_layout(body, body, {"paragraph_words": 10}, run=tmp_path)
    assert "paragraph has 11 words (limit 10)" in (tmp_path / "CLEANUP.md").read_text()
    with pytest.raises(PipelineError, match="paragraph has 11 words"):
        verify_layout(body, body, {"paragraph_words": 9}, run=tmp_path)


def test_repair_keeps_valid_edit_when_a_sibling_is_malformed():
    source = "The sign is negative. The coefficient is two."
    batch = Batch(1, [{"id": key} for key in ("sign", "size", "index")], {}, {}, "", {})
    reply = dict(edits=[dict(old="negative", new="positive"), dict(old="two", new=3)],
                 answers={key: dict(status="repaired", reason="Compared the proof.", edits=[n])
                          for n, key in enumerate(("sign", "size"), 1)})
    reply["answers"]["index"] = dict(status=["verify"], reason="This status should be a string.", edits=[])
    proposals, answers, log = salvage_batch(reply, batch, AnchorResolver(source), None, batch.label)
    assert proposals == [("001", 1, {"old": "negative", "new": "positive"})]
    assert answers == {"sign": reply["answers"]["sign"]}
    assert log["deferred"] == ["index", "size"]
    assert log["unresolved"] == {"size": "Invalid repair edit", "index": "Missing or invalid repair answer"}



def test_missing_statement_period_needs_cleanup_without_a_hold(tmp_path):
    before = "**Theorem 1.** Every coefficient is at most $2$.\n"
    verify_layout(before, before.replace("$2$.", "$2$"), {}, run=tmp_path)
    assert "Review the terminal period in the typeset statement" in (tmp_path / "CLEANUP.md").read_text()
    with pytest.raises(PipelineError, match="formula changed"):
        verify_layout(before, before.replace("$2$.", "$3$"), {}, run=tmp_path)
