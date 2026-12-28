import json
from types import SimpleNamespace

import pytest

import manuscript_layout as layout
import review_layout
import run_pipeline as pipeline


def test_checking_disclosure_belongs_in_closing_section():
    passage = "A proof assistant checked the theorem and its proof."
    body = f"# Result\n\n{passage}\n\n## Proof\n\nThe bound follows.\n"
    closing = body.replace(passage + "\n\n", "") + f"\n## Sources and checking\n\n{passage}\n"
    limits = layout.limits({"sections_per_example": 0})
    assert [row.check for row in layout.check(body, limits)] == ["disclosure"]
    assert list(layout.check(closing, limits)) == []


def test_gate_and_preflight_find_the_same_draft_defects():
    text = ("# Theorem\n\n## Proof\n\nLean checked the theorem.\n\n"
            "A paragraph " + "word " * 205 + "\n\nThe end.\n")
    limits = layout.limits({"section_words": 100})
    report = "\n".join(pipeline.formal_gate_findings(text, limits))
    for detail in ("Lean", "checking disclosure", "paragraph has", "section 'Proof'", "Worked examples:"):
        assert detail in report
    with pytest.raises(pipeline.PipelineError) as exc:
        review_layout.preflight("A shorter draft.", text, limits, [])
    for detail in ("Lean", "checking disclosure", "paragraph has", "section 'Proof'", "Worked examples:"):
        assert detail in str(exc.value)


def test_preflight_groups_repairs_and_summarizes_citations(tmp_path, capsys):
    from review_settling import preflight

    directory = tmp_path / "v1"
    (directory / "inputs").mkdir(parents=True)
    parent = "# Result\n\nA bound holds.\n"
    (directory / "inputs/manuscript.md").write_text(parent)
    (directory / "round.json").write_text('{"version": 1}')
    candidate = (parent + "\n## Proof\n\nLean checked the theorem.\n\n" + "word " * 205
                 + "\n\n## Other remarks\n\n" + "The citation check verified the original.\n\n" * 20)
    with pytest.raises(pipeline.PipelineError) as exc:
        preflight(directory, candidate, layout_limits=layout.limits({"sections_per_example": 0}))
    assert capsys.readouterr().out == ""
    message = str(exc.value)
    assert "paragraph has" in message and "checking disclosure" in message
    assert "20 citation" in message
    assert message.index("paragraph has") < message.index("20 citation")


def test_automatic_preflight_records_layout_and_disclosures_without_dropping_text(tmp_path):
    from review_settling import preflight

    directory = tmp_path / "release-review/v1"
    (directory / "inputs").mkdir(parents=True)
    source = directory / "inputs/manuscript.md"
    parent = "# Result\n\nA bound holds.\n"
    source.write_text(parent)
    (directory / "round.json").write_text('{"version": 1}')
    candidate = parent + "\nA proof assistant checked the theorem.\n\n" + "word " * 205 + "\n"
    limits = layout.limits({"sections_per_example": 0})
    with pytest.raises(pipeline.PipelineError, match="paragraph has"):
        preflight(directory, candidate, layout_limits=limits)
    preflight(directory, candidate, layout_limits=limits, continue_editorial=True)
    issues = (tmp_path / "ISSUES.md").read_text()
    assert "paragraph has 205 words" in issues
    assert "checking disclosure" in issues
    assert source.read_text() == parent


def test_failed_adjudication_saves_the_manuscript_and_diagnostic(tmp_path, monkeypatch):
    import auto_release as auto

    manuscript = tmp_path / "manuscript.md"
    manuscript.write_text("# Result\n\nThe text under review.\n")
    runner = SimpleNamespace(run_dir=tmp_path, plan={"settling_policy": 7, "cone_nodes": 1},
                             continue_editorial=True, refresh_budgets=lambda: None)
    monkeypatch.setattr(auto, "series_preferences", lambda _: {})

    def invalid_adjudication(_, **kwargs):
        assert kwargs["manuscript"] == manuscript
        raise auto.ValidationFailure("Adjudication did not return readable JSON after its retry.")

    monkeypatch.setattr(auto, "review", invalid_adjudication)
    args = SimpleNamespace(no_dispatch=False, call_cap=None, manuscript=manuscript,
                           source_pdf=None, preferences=None)
    auto.drive(runner, args)
    assert "Unusable review reply. Adjudication" in (tmp_path / "ISSUES.md").read_text()
    assert "Review work saved" in (tmp_path / "STOP.md").read_text()
    assert manuscript.read_text() == "# Result\n\nThe text under review.\n"


def test_redo_revise_archives_review_and_keeps_attempts(tmp_path, monkeypatch):
    import sqlite3
    from attempts import Attempts
    from portable_build import PortablePipeline
    from review_revision import review_attempts
    from fixture_config import fake_config

    cfg = fake_config(tmp_path)
    run = PortablePipeline(cfg, {"source_root": str(tmp_path), "cone_nodes": 1, "call_cap": 3}, tmp_path)
    old = tmp_path / "release-review/v1"
    old.mkdir(parents=True)
    (old / "round.json").write_text('{"version": 1}')
    (tmp_path / "STOP.md").write_text("Held on the old draft.")
    revision = cfg.folder("revise")
    revision.mkdir(parents=True)
    manifest = revision / "step-manifest.json"
    output = revision / "assembled-v12.md"
    output.write_text("Old text.")
    manifest.write_text('{"execution": {"status": "ok"}}')
    run.attempts = Attempts(tmp_path, 1, 3)
    with sqlite3.connect(run.attempts.path) as db:
        db.execute("INSERT INTO starts (job) VALUES ('release-citations/v1')")
    run.draft_start = "revise"

    def successful_jobs(_pipeline, _jobs, _force, **kwargs):
        output.write_text("New text.")
        manifest.write_text('{"execution": {"status": "ok", "end": "new"}}')

    monkeypatch.setattr(pipeline.Pipeline, "run_jobs", successful_jobs)
    job = SimpleNamespace(step="revise", manifest=manifest, marker=revision / ".incomplete")
    run.run_jobs([job], set())
    assert not (tmp_path / "release-review").exists()
    saved, = tmp_path.glob("draft-review-history/*/release-review/v1/round.json")
    assert json.loads(saved.read_text()) == {"version": 1}
    assert "old draft" not in (tmp_path / "STOP.md").read_text()
    assert len(Attempts(tmp_path, 1, 3).records()) == 1
    assert review_attempts(run).records() == []


def test_proposed_credits_wait_until_release_decision(tmp_path, monkeypatch):
    from contextlib import nullcontext
    import auto_release as auto

    review = tmp_path / "release-review/v1"
    review.mkdir(parents=True)
    (review / "round.json").write_text('{"version": 1, "slots": {}, "review_workflow": {"max_rounds": 3}}')
    calls = []
    credits = "Owner decision pending: credits"
    repair = "v1/reader/F1: Correct the bound."
    current = [dict(version=1, status="held", blockers=[credits, repair], obligations=[]),
               dict(version=2, status="held", blockers=[credits], obligations=[])]
    second = review.with_name("v2")
    second.mkdir()
    (second / "round.json").write_text('{"version": 2, "review_workflow": {"max_rounds": 3}}')
    p = SimpleNamespace(run_dir=tmp_path, plan={"settling_policy": 7, "cone_nodes": 1},
                        family_budget=None, refresh_budgets=lambda: None, run_lock=nullcontext)
    monkeypatch.setattr(auto, "review", lambda *_args, **_kw: calls.append("review"))
    monkeypatch.setattr(auto, "checked_disposition", lambda _root: current[min(calls.count("review") - 1, 1)])
    monkeypatch.setattr(auto, "finish_review", lambda *a: None)
    monkeypatch.setattr(auto.settling, "not_converging", lambda *a, **k: None)
    monkeypatch.setattr(auto.settling, "rules", lambda *a: [])
    monkeypatch.setattr(auto, "series_preferences", lambda p: {})
    monkeypatch.setattr(auto, "review_attempts", lambda p: None)
    monkeypatch.setattr("review_revision.concordance_failures", lambda d: {})

    def plan(_directory, _state, disposition):
        assert disposition["blockers"] == [repair]
        return [], 0

    monkeypatch.setattr(auto.repair_batches, "plan", plan)
    monkeypatch.setattr(auto, "repair_budget", lambda *a, **kw: None)
    monkeypatch.setattr(auto, "initial_routes", lambda *a: ({}, {}))

    def repair_draft(*args, **kwargs):
        calls.append("repair")
        assert "proposed, not confirmed" in args[5]["credits"]
        return tmp_path / "repaired.md", None

    monkeypatch.setattr(auto, "repair", repair_draft)
    args = SimpleNamespace(no_dispatch=False, preferences=None, source_pdf=None, manuscript=None, call_cap=10)
    with pytest.raises(auto.RunPaused, match="credits|preferences"):
        auto.drive(p, args)
    assert calls == ["review", "repair", "review"]
    form = json.loads((tmp_path / "preferences.json").read_text())
    assert form[0]["status"] == "proposed, not confirmed"
    assert "Ready for owner" not in (tmp_path / "STOP.md").read_text()


def test_review_skill_passes_options_in_zsh(tmp_path):
    from pathlib import Path
    import subprocess

    skill = Path(__file__).parents[1] / "skills/review/SKILL.md"
    script = skill.read_text().split("```sh")[-1].split("```", 1)[0]
    fake = tmp_path / "fake CLI"
    fake.write_text("#!/bin/sh\nprintf '<%s>\\n' \"$@\"\n")
    fake.chmod(0o755)
    env = dict(LX=str(fake), run_id="test", call_cap="8", disposition="pending",
               review_policy="7", convergence="running", revision="/tmp/edited paper.md",
               source_pdf="/tmp/source copy.pdf", amendment="/tmp/owner form.json")
    result = subprocess.run(["zsh", "-c", script], env=env, text=True, capture_output=True, check=True)
    args = result.stdout.splitlines()
    assert args.count("<--revision>") == 2
    assert args.count("</tmp/edited paper.md>") == 2
    assert args[-4:] == ["<--source-pdf>", "</tmp/source copy.pdf>",
                        "<--amend-owner-decisions>", "</tmp/owner form.json>"]


def test_revise_from_reviewed_uses_saved_text_and_only_new_reports(tmp_path):
    from portable_build import PortablePipeline
    from fixture_config import fake_config

    cfg = fake_config(tmp_path, steps=["status", "revise"])
    manuscript = tmp_path / "latest.md"
    opening = "# Result\n\nThe opening stays.\n\n$$x=2$$\n\n## Example\n\nTake x = 2.\n"
    manuscript.write_text("## About this document\n\nCredits pending owner review.\n\n" + opening)
    side = manuscript.with_name("concordance.md")
    side.write_text("Side concordance.\n")
    report = tmp_path / "feedback.md"
    report.write_text("Keep the opening and the worked example.\n")
    run = PortablePipeline(cfg, {"source_root": str(tmp_path), "concordance": "concordance.md"}, tmp_path / "run")
    run.requested_reader_reports = ([report], manuscript, True)
    run.load_reader_reports()
    for path in (report, manuscript, side):
        path.unlink()
    resumed = PortablePipeline(cfg, run.plan, run.run_dir)
    resumed.load_reader_reports()
    resumed.gate_facts = ""
    job = resumed.job("revise", cfg.folder("revise"), planning=True)
    staged = {target: source for source, target in job.inputs}
    assert staged["previous/assembled.md"].read_text() == opening
    assert staged["previous/concordance.md"].read_text() == "Side concordance.\n"
    assert staged["reader-reports/report-1.md"].read_text().startswith("Keep the opening")
    assert "report.md" not in staged and not any(name.startswith("review/") for name in staged)
    assert "Preserve the opening, displays, and worked examples" in job.prompt
