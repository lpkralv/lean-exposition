from contextlib import nullcontext
import json
from types import SimpleNamespace

import pytest

import auto_release as auto
import owner_decisions as owner
from attempts import Attempts
from portable_build import PortablePipeline
import review_history
import run_pipeline as pipeline
from fixture_config import fake_config


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def test_nondefault_owner_answer_reopens_ready_paper(tmp_path, monkeypatch):
    root = tmp_path / "release-review"
    directory = root / "v1"
    state = {"version": 1, "slots": {}, "hashes": {"manuscript.md": "fixture"}, "auto_review": True,
             "review_workflow": {"max_rounds": 3}}
    form_bytes = json.dumps(owner.form()).encode()
    initial = owner.prepare(form_bytes, "Demo.root")
    digest = owner.store(tmp_path, form_bytes, initial)
    state["review_workflow"]["features"] = ["owner-decisions"]
    state["owner_decisions"] = digest
    put(directory / "round.json", state)
    draft = directory / "inputs/manuscript.md"
    draft.parent.mkdir()
    draft.write_text("# Bounds\n\n## About this document\n\nSeminar notes.\n")
    put(tmp_path / "auto/proposed-preferences.json", {"contact": "Which corrections contact should appear?"})
    answer = "Add the contact line Corrections: editor@example.org"
    form = tmp_path / "answered.json"
    put(form, [{"preference": "contact", "owner": "Editor", "date": "2026-12-23", "answer": answer}])
    current = dict(version=1, status="ready for owner", blockers=[])
    p = SimpleNamespace(run_dir=tmp_path, plan=dict(state, settling_policy=7, cone_nodes=1, root="Demo.root"),
                        family_budget=None, refresh_budgets=lambda: None, run_lock=nullcontext)

    def review(_p, revision=None, **kwargs):
        if revision:
            assert "Corrections: editor@example.org" in revision.read_text()
            raw = kwargs["amend"].read_bytes()
            updated = owner.prepare(raw, p.plan["root"], initial)
            owner.enforce(updated, revision.read_bytes(), directory / "inputs")
            put(root / "v2/round.json", dict(state, version=2, owner_decisions=owner.store(tmp_path, raw, updated),
                                            publication_choices=kwargs["publication_choices"]))
            current["version"] = 2

    monkeypatch.setattr(auto, "review", review)
    monkeypatch.setattr(auto, "checked_disposition", lambda _root: current.copy())
    monkeypatch.setattr(auto, "finish_review", lambda *_: None)
    monkeypatch.setattr(auto, "series_preferences", lambda *_: {})
    monkeypatch.setattr(auto, "review_attempts", lambda *_: None)
    monkeypatch.setattr(auto.revisers, "selected", lambda _: "journal-1")

    def edit(_directory, _state, _attempts, _stage, _reader, _prompt, files, validate, *_a, **_kw):
        assert answer in files["publication-answers.json"].read_text()
        response = {"edits": [{"line": 5, "after": "Seminar notes.", "insert": "Corrections: editor@example.org"}]}
        validate(response)
        return response

    def verify(_directory, _state, _attempts, files, ids, *_a, **_kw):
        assert "Corrections: editor@example.org" in files["candidate.md"].read_text()
        return {key: {"verdict": "verified"} for key in ids}

    monkeypatch.setattr(auto, "editorial", edit)
    monkeypatch.setattr(auto, "verdicts", verify)
    args = SimpleNamespace(no_dispatch=False, preferences=form, source_pdf=None, call_cap=None)
    auto.drive(p, args)
    assert current["version"] == 2
    assert (tmp_path / "STOP.md").read_text().startswith("# Ready for owner")


def review_run(tmp_path):
    cfg = fake_config(tmp_path)
    run = PortablePipeline(cfg, {"source_root": str(tmp_path)}, tmp_path / "run")
    directory = run.run_dir / "release-review/v1"
    put(directory / "round.json", {"version": 1})
    run.attempts = Attempts(run.run_dir, 1, None)
    return run, directory


def test_redraft_preserves_unconfirmed_proposal_and_pending_form(tmp_path):
    run, _ = review_run(tmp_path)
    put(run.run_dir / "auto/proposed-preferences.json", {"contact": "Which correction address?"})
    form = auto.owner_form(["contact"])
    form[0]["answer"] = "Corrections: editor@example.org"
    put(run.run_dir / "preferences.json", form)
    review_history.archive_review_for_redraft(run.run_dir, run.attempts)
    assert auto.unconfirmed_preferences(run.run_dir) == {"contact": "Which correction address?"}
    assert json.loads((run.run_dir / "preferences.json").read_text()) == form


def test_redraft_passes_open_math_and_owner_rulings_to_both_reviews(tmp_path, monkeypatch):
    from release_review import reader_packet
    from review_revision import findings

    run, directory = review_run(tmp_path)
    math, editorial, citation, fixed = ("v1/journal-1/F1", "v1/journal-1/F2",
                                         "v1/journal-1/F3", "v1/journal-1/F4")
    put(directory / "findings.json", {
        math: {"observation": "A denominator may vanish."},
        editorial: {"observation": "Use the definition before this paragraph."},
        citation: {"observation": "The locator needs checking."},
        fixed: {"observation": "An earlier gap was closed."},
    })
    put(directory / "disposition.json", {
        "version": 1, "status": "held",
        "blockers": [f"{math}: A denominator may vanish.", f"{editorial}: Owner requires repair.",
                     f"{citation}: The locator needs checking."],
        "issues": {
            "a": {"ids": [math], "mathematical_ids": [math], "state": "open",
                  "claim": "A denominator may vanish.", "passage": "Divide by x."},
            "b": {"ids": [editorial], "state": "open", "claim": "A premise appears too late."},
            "c": {"ids": [citation], "state": "open", "claim": "The locator needs checking."},
            "d": {"ids": [fixed], "mathematical_ids": [fixed], "state": "closed"},
        },
        "owner_rulings": [{"id": editorial, "decision": "require-fix", "reason": "State the premise first."}],
    })
    monkeypatch.setattr("review_revision.checked_disposition",
                        lambda _root: pipeline.read_record(directory / "disposition.json"))
    folder = run.config.folder("revise")
    folder.mkdir(parents=True)
    (folder / "assembled-v12.md").write_text("Divide by x.\n")
    put(folder / "step-manifest.json", {"execution": {"status": "ok"}})
    run.gate_facts = ""
    job = run.job("revise", folder, planning=True, assembly=tmp_path / "assembled.md")
    monkeypatch.setattr(run, "skipped", lambda *_: False)

    def revise(_run, jobs, *_args, **_kwargs):
        comments = dict(jobs[0].generated)["carried-review.md"]
        assert "A denominator may vanish." in comments and "State the premise first." in comments
        assert "The locator needs checking." not in comments and "An earlier gap was closed." not in comments
        job.outputs[-1][0].write_text("Divide by x when x is nonzero.\n")

    monkeypatch.setattr(pipeline.Pipeline, "run_jobs", revise)
    run.run_jobs([job], set())
    carried = review_history.redraft_boundary(run.run_dir)["findings"]
    assert {row["id"] for row in carried} == {math, editorial}
    new = run.run_dir / "release-review/v1"
    new.mkdir(parents=True)
    result = findings(new, {"version": 1, "slots": {}, "carried_findings": carried})
    inputs = new / "inputs"
    (inputs / "briefs").mkdir(parents=True)
    (inputs / "briefs/prose.md").write_text("{manuscript}\n")
    (inputs / "manuscript.md").write_text("Divide by x when x is nonzero.\n")
    packet = review_history.carried_review_text(carried)
    (inputs / "carried-review.md").write_text(packet)
    hashes = {name: review_history.sha((inputs / name).read_bytes())
              for name in ("manuscript.md", "carried-review.md")}
    state = dict(version=1, slots={"prose": {"role": "prose", "engine": {}}}, reader="students",
                 carried_findings=carried, manuscript_sha256=hashes["manuscript.md"], hashes=hashes)
    prompt, attachments, _ = reader_packet("prose", new, state)
    assert "Check which findings or owner require-fix rulings still apply" in prompt["prompt"]
    assert "carried-review.md" in attachments
    assert len(result) == 2
    assert all("Carried over: check whether the new draft still has this" in row["observation"]
               for row in result.values())


@pytest.mark.parametrize("changed", [True, False])
def test_failed_revise_then_plain_run_archives_only_after_text_changes(tmp_path, monkeypatch, changed):
    run, directory = review_run(tmp_path)
    folder = run.config.folder("revise")
    folder.mkdir(parents=True)
    source = folder / "assembled-v12.md"
    source.write_text("Old draft.\n")
    manifest = folder / "step-manifest.json"
    put(manifest, {"execution": {"status": "ok"}})
    marker = folder / ".incomplete"
    job = SimpleNamespace(step="revise", manifest=manifest, marker=marker)
    monkeypatch.setattr(run, "skipped", lambda *_: False)
    run.draft_start = "revise"

    def fail(*_args, **_kwargs):
        marker.touch()
        source.unlink()
        put(manifest, {"execution": {"status": "failed"}})
        raise pipeline.PipelineError("Provider failed")

    monkeypatch.setattr(pipeline.Pipeline, "run_jobs", fail)
    with pytest.raises(pipeline.PipelineError, match="Provider failed"):
        run.run_jobs([job], set())
    assert (directory / "round.json").is_file()
    del run.draft_start

    def succeed(*_args, **_kwargs):
        source.write_text("A meaningfully changed draft.\n" if changed else "Old draft.\n")
        marker.unlink(missing_ok=True)
        put(manifest, {"execution": {"status": "ok"}})

    monkeypatch.setattr(pipeline.Pipeline, "run_jobs", succeed)
    run.run_jobs([job], set())
    assert not (run.run_dir / "redraft-pending.json").exists()
    assert directory.exists() is not changed
    archives = list(run.run_dir.glob("draft-review-history/*/release-review/v1/round.json"))
    assert [json.loads(path.read_text())["version"] for path in archives] == ([1] if changed else [])


def test_interrupted_review_carries_unresolved_parent_math_and_frozen_ruling(tmp_path):
    run, previous = review_run(tmp_path)
    old_math, pending = "v1/journal-1/F1", "v1/journal-1/F2"
    put(previous / "findings.json", {
        old_math: {"observation": "A denominator may vanish."},
        pending: {"observation": "A premise appears too late."},
    })
    put(previous / "disposition.json", {
        "version": 1, "blockers": [f"{old_math}: A denominator may vanish."],
        "issues": {"a": {"ids": [old_math], "mathematical_ids": [old_math], "state": "open"}},
    })
    put(previous.parent / "v2/round.json", {
        "version": 2,
        "candidate_rulings": [{"id": pending, "decision": "require-fix", "reason": "State the premise first."}],
    })
    carried = review_history.redraft_findings(run.run_dir, run.plan)
    assert [row["id"] for row in carried] == [old_math, pending]
    assert carried[0]["mathematical"] is True
    assert carried[1]["require_fix"] == "State the premise first."
