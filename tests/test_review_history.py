import json
from pathlib import Path

import pytest

from test_release_review import plan_review_run


def record(path):
    return json.loads(path.read_bytes())


def events(run):
    return [record(p) for p in sorted((run / "review-history/events").glob("*.json"))]


def test_handoffs_through_partial_review_retry_and_export(tmp_path, monkeypatch):
    cli, run = plan_review_run(tmp_path, monkeypatch, workflow=True)
    manifest = record(run / "plan.json")["review_workflow"]
    assert manifest["features"] == ["review-history"]
    cli("run", run.name)
    paused = cli("review", run.name, "--call-cap", "0", check=False)
    assert "call cap" in paused.stderr
    assert events(run)[-1]["data"]["status"] == "paused"
    assert record(run / "release-review/v1/round.json")["review_workflow"] == manifest
    failed = cli("review", run.name, "--call-cap", "100", FAIL_COLD="yes", check=False)
    assert "cold_read-2" in failed.stderr
    ledger = record(run / "findings-ledger.json")
    assert ledger["slots"]["cold_read-2"] == "pending"
    assert ledger["slots"]["journal-1"] == "complete"
    prior = ledger["issues"]["v1/adversarial-1/F1"]
    assert prior["status"] == "open"
    assert prior["report_line"] >= 6
    event_id = events(run)[-1]["invocation"]
    # Restore the event directory to immediately before the last committed
    # reader was observed. Keep round.json, the report and paid attempts.
    files = sorted((run / "review-history/events").glob("*.json"))
    last_reader = max(i for i, path in enumerate(files)
                      if record(path)["stage"].startswith("reader/") and record(path)["data"]["slot"]["status"] == "complete")
    recovered_stage = record(files[last_reader])["stage"]
    for path in files[last_reader:]:
        path.unlink()
    annotation = run / "review-history/annotations" / (event_id + ".md")
    annotation.parent.mkdir()
    annotation.write_text("MANUAL-CANARY says every issue is fixed.")
    (run / "NOTES.md").write_text("ALTERED-NOTES-CANARY")
    (run / "findings-ledger.json").unlink()
    cli("review", run.name)
    saved = (run / "findings-ledger.json").read_bytes()
    assert b"CANARY" not in saved
    assert "MANUAL-CANARY" in (run / "NOTES.md").read_text()
    assert "ALTERED-NOTES" not in (run / "NOTES.md").read_text()
    ledger = json.loads(saved)
    a, b = (ledger["issues"]["v1/"+slot+"/F1"] for slot in ("adversarial-1", "journal-1"))
    assert a["id"] != b["id"] and a["ruling"]["group"] == b["ruling"]["group"]
    assert a["anchors"][-1]["line"] == b["anchors"][-1]["line"]
    assert a["status"] != "fixed" and b["status"] != "fixed"
    resumed = [e for e in events(run) if e["stage"] == "reader/journal-1" and e["version"] == 1]
    assert len(resumed) == 1
    recovered = [e for e in events(run) if e["stage"] == recovered_stage and e["version"] == 1
                 and e["data"]["slot"]["status"] == "complete"]
    assert len(recovered) == 1
    assert any(e["stage"] == "invocation" and e["invocation"] == event_id and e["data"]["status"] == "interrupted"
               for e in events(run))
    assert "v1/adversarial-1/F1" in (run / "SUMMARY.md").read_text()
    assert (run / "release-review/v2/SUMMARY.md").read_bytes() == (run / "SUMMARY.md").read_bytes()
    for trace in (tmp_path / "calls-later").read_text().splitlines():
        prompt = json.loads(trace)[1]
        assert "CANARY" not in prompt and "Your prior observations" in prompt
    refusal = cli("review", run.name, "--revision", run / "NOTES.md", check=False)
    assert "cannot supply evidence" in refusal.stderr
    dest = tmp_path / "bundle"
    failed = cli("export", run.name, "--dest", dest, "--sha256", "bad", check=False)
    assert "SHA-256 differs" in failed.stderr
    assert events(run)[-1]["data"]["status"] == "failed"
    cli("export", run.name, "--dest", dest)
    assert not list(dest.rglob("NOTES.md"))
    assert (run / "findings-ledger.json").read_bytes() == saved
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "src/engine"))
    import review_history as h
    handoffs = [run / name for name in ("NOTES.md", "SUMMARY.md", "release-review/v1/SUMMARY.md")]
    before = [path.read_bytes() for path in handoffs]
    session = h.History(run, record(run / "plan.json"), "rebuild")
    session.render()
    assert [path.read_bytes() for path in handoffs] == before
    plan = record(run / "plan.json")
    plan["review_workflow"]["schema"] = 2
    (run / "plan.json").write_text(json.dumps(plan))
    assert "unsupported review workflow" in cli("review", run.name, check=False).stderr


def test_legacy_switch_and_event_tampering(tmp_path, monkeypatch):
    cli, run = plan_review_run(tmp_path, monkeypatch)
    assert record(run / "plan.json")["root"] == "Example.tri_twice"
    assert not (run / "NOTES.md").exists() and not (run / "review-history").exists()
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "src/engine"))
    import review_history as h
    dest = tmp_path / "offline"
    cli("history-shadow", run.name, "--dest", dest)
    shadow = dest / run.name
    assert record(shadow / "findings-ledger.json")["issues"] == {}
    assert "Offline history shadow" in cli("run", run.name, "--state-dir", dest, check=False).stderr
    assert not (run / "review-history").exists()
    plan = record(run / "plan.json")
    plan["review_workflow"] = h.workflow()
    (run / "plan.json").write_text(json.dumps(plan))
    assert "new plan" in cli("run", run.name, check=False).stderr
    h.seal(run, plan)
    session = h.History(run, plan, "plan")
    session.refresh()
    event = next(session.folder.glob("*.json"))
    event.chmod(0o600)
    event.write_bytes(event.read_bytes().replace(b'"command": "plan"', b'"command": "export"'))
    with pytest.raises(h.PipelineError, match="Invalid review history event"):
        h.History(run, plan, "review")


def test_anchor_coordinates_and_unknowns(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "src/engine"))
    from review_history import Document
    doc = Document("# Résultat\r\n\r\nα λ λ\r\n".encode(), 3)
    a = doc.anchor(3, "α")
    assert (a["byte_interval"], a["column"], a["block"], a["section"]) == ([15, 17], 1, 2, ["Résultat"])
    assert doc.anchor(3, "λ")["binding"] == "unknown"
    assert doc.anchor(1, "α")["binding"] == "unknown"


def test_closure_carries_only_with_complete_context_and_evidence(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "src/engine"))
    import review_history as h
    writer = dict(backend="claude", model="writer")
    checker = dict(backend="codex", model="checker")
    run = tmp_path.resolve()
    plan = dict(review_workflow=h.workflow())
    h.seal(run, plan)
    session = h.History(run, plan, "review")
    raw = b"# Claim\n\nUse every prime.\n"
    d1 = h.Document(b"Use each prime.", 1)
    d2 = h.Document(raw, 2)
    d3 = h.Document(raw, 3)
    original = d1.anchor(1, "each prime")
    repaired = d2.anchor(3, "every prime")
    key = "v1/journal-1/F1"
    observation = "Use the agreed wording throughout."
    identifiers = [key, "v1/journal-2/F1"]
    ruled = dict(decision="accept", group=key, actor=writer, protected=False,
                 classification="style", contested=False, anchor=original)
    sidecar = run / "delta-result.json"
    sidecar.write_bytes(b"independent evidence")
    dependencies = {"manuscript.md": d2.digest, "evidence/premise.lean": "abc", "edition.pdf": "123"}
    def freeze(doc):
        return dict(manuscript_sha256=doc.digest, assignments={"journal-2": writer}, review_policy=6,
                    review_workflow=plan["review_workflow"], dependencies=dict(dependencies, **{"manuscript.md": doc.digest}))
    session.emit(1, "freeze", {}, freeze(d1))
    session.emit(1, "reader/journal-1", {}, dict(slot=dict(status="complete", engine=writer), binding="manifest-verified",
                 rows={key: dict(observation=observation, report="r", line=7, report_sha256="s", anchor=original)}))
    session.emit(1, "adjudicate", {}, dict(result=[
        dict(ruled, id=key, reason=observation),
        dict(ruled, id=identifiers[1], reason="Also check zero.", decision="partly",
             protected=True, classification="mathematical-error", original_id="editor/F1")],
        actor=writer, binding="manifest-verified"))
    session.emit(2, "freeze", {}, freeze(d2))
    session.emit(2, "delta", session.refs(sidecar), dict(actor=checker, binding="manifest-verified", inputs=dependencies,
                 result=dict(findings=[dict(id=k, resolved=True, reason="Checked both uses.") for k in identifiers],
                             checks={k: {"passed": True} for k in ("statements","fidelity","citations","collateral","new_claims")}),
                 positive_anchors=dict.fromkeys(identifiers, repaired), obligations={key: observation}))
    def project():
        return h.reduce_events(session.events, run.name)["issues"]
    assert project()[key]["status"] == "fixed"
    assert project()[identifiers[1]]["status"] == "open"
    assert project()[identifiers[1]]["ruling"]["original_id"] == "editor/F1"
    session.emit(3, "freeze", {}, freeze(d3))
    state = dict(freeze(d3), hashes=dependencies)
    for change in ({"edition.pdf": "different edition"}, {"evidence/premise.lean": "changed hypothesis"}):
        session.rebind(run / "v3", dict(state, hashes=dependencies | change), d3)
        assert project()[key]["status"] == "open"
    moved = h.Document(b"# Other hypotheses\n\nMore context.\n\nUse every prime.\n", 3)
    session.rebind(run / "v3", dict(state, hashes=dependencies | {"manuscript.md": moved.digest}), moved)
    assert project()[key]["status"] == "open"
    session.rebind(run / "v3", state, d3)
    row = project()[key]
    assert row["status"] == "fixed" and row["anchors"][-1]["version"] == 3
    assert row["closure"]["signer"] == checker and row["closure"]["version"] == 2


def test_only_explicit_bound_reconciliation_links_observations(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "src/engine"))
    from review_history import reconcile_observations
    old, new = "v1/reader/F1", "v2/reader/F1"
    actor = dict(model="reader", backend="claude")
    issues = {key: dict(observation="Inference fails at zero", observation_binding="manifest-verified",
                        ruling_binding="manifest-verified", ruling_actor=actor,
                        ruling=dict(anchor=dict(binding="located")), status="open") for key in (old, new)}
    row = dict(old=old, new=new, inference="Both divide by the possibly zero rank.", relation="alias")
    data = dict(binding="unknown", result=dict(reconciliations=[row]), actor=dict(backend="codex", model="checker"),
                reconciliation_scope={key: "Inference fails at zero" for key in (old, new)})
    reconcile_observations(issues, data, dict(version=2))
    assert "reconciliations" not in issues[new]
    reconcile_observations(issues, dict(data, binding="manifest-verified"), dict(version=2))
    assert issues[new]["reconciliations"] == [dict(row, version=2)]
    assert issues[new]["status"] == issues[old]["status"] == "open"
