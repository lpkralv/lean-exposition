from contextlib import nullcontext
from types import SimpleNamespace

import pytest

import auto_release as auto
from attempts import Attempts
from run_pipeline import PipelineError, RunPaused, read_record
import review_settling as settling
from test_review_settling import put


def freeze_count(root, version, blockers):
    folder = root / f"v{version}"
    put(folder / "round.json", {
        "version": version, "review_workflow": {"convergence": 1, "accept_limitations": 1},
    })
    current = dict(version=version, status="held" if blockers else "ready for owner",
                   blockers=blockers, obligations=[])
    put(folder / "disposition.json", current)
    return current


@pytest.mark.parametrize("counts", [(5, 4, 5, 4), (4, 4, 4)])
def test_review_stops_two_rounds_after_its_last_best_count(tmp_path, counts):
    for version, count in enumerate(counts, 1):
        blockers = [f"Required finding {n}" for n in range(count)]
        freeze_count(tmp_path, version, blockers)
    assert settling.not_converging(tmp_path, len(counts) - 1) is None
    assert "did not decrease" in settling.not_converging(tmp_path, len(counts))


@pytest.mark.parametrize("boundary", [[], [settling.DOCUMENT_LIMITATIONS]], ids=["ready", "documentation"])
def test_open_count_restarts_after_zero(tmp_path, boundary):
    for version, count in enumerate((5, 0, 3, 1, 1, 2), 1):
        freeze_count(tmp_path, version, [f"Finding {n}" for n in range(count)] if count else boundary)
    for version in (3, 4, 5):
        assert settling.not_converging(tmp_path, version) is None
    assert settling.not_converging(tmp_path, 6).endswith("(1, 1, 2).")


@pytest.mark.parametrize("counts", [(0, 0, 0), (0, 1, 0, 1, 0)])
def test_documentation_holds_still_stop_after_three_attempts(tmp_path, counts):
    freeze_count(tmp_path, 1, [])
    for version, count in enumerate(counts, 2):
        blockers = [f"Finding {n}" for n in range(count)] or [settling.DOCUMENT_LIMITATIONS]
        freeze_count(tmp_path, version, blockers)
    for version in range(1, len(counts) + 1):
        assert settling.not_converging(tmp_path, version) is None
    assert settling.not_converging(tmp_path, len(counts) + 1) == (
        "Review remained held at zero open findings after two further attempts.")


def test_call_ledger_allows_uncapped_new_runs_and_keeps_explicit_caps(tmp_path):
    put(tmp_path / "plan.json", {"review_workflow": {"convergence": 1}})
    attempts = Attempts(tmp_path, 1, None)
    import sqlite3
    with sqlite3.connect(attempts.path) as db:
        db.execute("INSERT INTO starts (job) VALUES ('gate')")
        attempts.check(db, 90)
        with pytest.raises(RunPaused, match=r"1 prior calls \+ 1 pending exceeds call cap 1"):
            Attempts(tmp_path, 1, 1).check(db, 1)
    assert [row["job"] for row in attempts.records()] == ["gate"]
    put(tmp_path / "plan.json", {"review_workflow": {"max_rounds": 3}})
    with sqlite3.connect(attempts.path) as db:
        with pytest.raises(RunPaused, match="needs an approved call cap"):
            Attempts(tmp_path, 1, None).check(db, 1)


@pytest.mark.parametrize("mode", ["failed step", "incomplete round", "unchanged candidate", "parked without progress"])
def test_auto_does_not_loop_without_a_completed_new_round(tmp_path, monkeypatch, mode):
    run = tmp_path
    root = run / "release-review"
    finding = "v1/journal/F1: Correct the claim."
    status = freeze_count(root, 1, [finding])
    workflow = {"convergence": 1, "accept_limitations": 1}
    put(root / "v1/round.json", dict(version=1, slots={}, review_workflow=workflow))
    draft = root / "v1/inputs/manuscript.md"
    draft.parent.mkdir(parents=True)
    draft.write_text("# Paper\n\nAn unresolved claim.\n")
    if mode == "incomplete round":
        put(root / "v2/round.json", dict(version=2, slots={}, review_workflow=workflow))
    p = SimpleNamespace(run_dir=run, config=SimpleNamespace(archive=run),
                        plan={"settling_policy": 7, "review_workflow": workflow, "cone_nodes": 1},
                        family_budget=None, refresh_budgets=lambda: None, run_lock=nullcontext)
    seen = 0

    def review(*args, **kwargs):
        nonlocal seen
        seen += 1
        assert seen <= 3, "Automatic review revisited a round indefinitely"
        if mode == "failed step":
            raise PipelineError("reader timed out after retry")

    monkeypatch.setattr(auto, "review", review)
    if mode == "parked without progress":
        from review_parking import obligation
        status["blockers"] = ["Citation evidence is missing."]
        status["obligations"] = [obligation("v1/citation/K", "citation", status["blockers"][0], "Recheck source.")]
        monkeypatch.setattr("review_parking.would_park", lambda record: bool(record.get("obligations")))
    monkeypatch.setattr(auto, "checked_disposition", lambda _root: status)
    monkeypatch.setattr(auto, "finish_review", lambda *_: None)
    monkeypatch.setattr(auto, "series_preferences", lambda *_: {})
    monkeypatch.setattr(auto, "review_attempts", lambda *_: None)
    monkeypatch.setattr("review_revision.concordance_failures", lambda *_: {})
    monkeypatch.setattr(auto.repair_batches, "plan", lambda *_a, **_k: ([], 0))
    monkeypatch.setattr(auto, "initial_routes", lambda *_: ({}, {}))
    monkeypatch.setattr(auto, "repair_budget", lambda *_a, **_k: None)
    monkeypatch.setattr(auto, "repair", lambda *_a, **_k: (draft, None))
    args = SimpleNamespace(no_dispatch=False, preferences=None, source_pdf=None, call_cap=None)
    if mode == "failed step":
        with pytest.raises(PipelineError, match="reader timed out"):
            auto.drive(p, args)
        assert "reader timed out" in (run / "auto-diagnostic.txt").read_text()
        assert "0 calls used." in (run / "STOP.md").read_text()
    elif mode == "incomplete round":
        with pytest.raises(RunPaused, match="v2.*incomplete"):
            auto.drive(p, args)
        assert "v2" in (run / "STOP.md").read_text()
    else:
        auto.drive(p, args)
        assert "Convergence stopped" in (run / "STOP.md").read_text()
        assert "unchanged" in (run / "STOP.md").read_text()


def test_new_plan_dispatch_estimate_and_explicit_override(tmp_path):
    import re
    import shutil
    from test_portable_cli import FIXTURE, TOOL, invoke, planned, stub_models

    project = tmp_path / "checkout"
    shutil.copytree(FIXTURE, project, ignore=shutil.ignore_patterns(".lake"))
    state = tmp_path / "state"
    cli = TOOL / "scripts/lean-exposition"
    run = planned(invoke(cli, project, state, "plan", "--root", "tri_twice", "--models", stub_models(tmp_path)))
    target = run / "target.toml"
    target.write_text(re.sub(r"^steps = .*", 'steps = ["status"]', target.read_text(), flags=re.M))

    first = invoke(cli, project, state, "run", run.name)
    assert first.stdout.index("estimate for remaining") < first.stdout.index("Running status")
    assert "Call cap: unlimited" in first.stdout and "Calls used: 1" in first.stdout
    assert "Version limit:" not in invoke(cli, project, state, "status", run.name).stdout
    capped = invoke(cli, project, state, "run", run.name, "--force", "status", "--call-cap", "1", check=False)
    assert "exceeds call cap 1" in capped.stderr
    uncapped = invoke(cli, project, state, "run", run.name, "--force", "status", "--no-call-cap")
    assert "Calls used: 2" in uncapped.stdout
    assert read_record(run / "plan.json")["call_cap"] is None


@pytest.mark.parametrize("counts", [(4, 3, 2, 1, 0), (5, 0, 3, 1, 0)],
                         ids=["improving", "owner-answer-reopens-ready"])
def test_auto_can_finish_after_more_than_three_rounds(tmp_path, monkeypatch, counts):
    root = tmp_path / "release-review"
    workflow = {"convergence": 1, "accept_limitations": 1}
    remaining = iter(counts)
    freeze_count(root, 1, ["Already frozen"])
    p = SimpleNamespace(run_dir=tmp_path, config=SimpleNamespace(archive=tmp_path),
                        plan={"settling_policy": 7, "review_workflow": workflow, "cone_nodes": 1},
                        family_budget=None, refresh_budgets=lambda: None, run_lock=nullcontext)
    current = {}
    applied = {}
    preference = None
    if 0 in counts[:-1]:
        preference = tmp_path / "answer.json"
        put(preference, [{"preference": "contact", "owner": "Editor", "date": "2026-12-23",
                          "answer": "Add Corrections: editor@example.org"}])
        monkeypatch.setattr(auto, "repair_publication_choices", lambda *_: tmp_path / "with-contact.md")

    def review(*args, **kwargs):
        version = current.get("version", 0) + 1
        count = next(remaining)
        if changes := kwargs.get("publication_choices"):
            assert version == 3 and set(changes) == {"contact"}
            applied.update(changes)
        current.update(freeze_count(root, version, [f"Finding {n}" for n in range(count)]))
        directory = root / f"v{version}"
        put(directory / "round.json", dict(version=version, slots={}, auto_review=True,
                                           review_workflow=workflow, publication_choices=applied))

    monkeypatch.setattr(auto, "review", review)
    monkeypatch.setattr(auto, "checked_disposition", lambda _: current.copy())
    monkeypatch.setattr(auto, "finish_review", lambda *_: None)
    monkeypatch.setattr(auto, "series_preferences", lambda *_: {})
    monkeypatch.setattr(auto, "review_attempts", lambda *_: None)
    monkeypatch.setattr("review_revision.concordance_failures", lambda *_: {})
    monkeypatch.setattr(auto.repair_batches, "plan", lambda *_a, **_k: ([], 0))
    monkeypatch.setattr(auto, "initial_routes", lambda *_: ({}, {}))
    monkeypatch.setattr(auto, "repair_budget", lambda *_a, **_k: None)
    monkeypatch.setattr(auto, "repair", lambda *_a, **_k: (tmp_path / "repaired.md", None))
    args = SimpleNamespace(no_dispatch=False, preferences=preference, source_pdf=None, call_cap=None)
    auto.drive(p, args)
    assert current["version"] == len(counts)
    assert set(applied) == ({"contact"} if preference else set())
    assert (tmp_path / "STOP.md").read_text().startswith("# Ready for owner")
