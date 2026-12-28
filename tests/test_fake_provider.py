"""Exercise the real release packet, dispatch envelopes, receipts and guards."""

from dataclasses import asdict
from hashlib import sha256
import json
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from attempts import Attempts, DISPATCH_DENIED, FAKE_PROVIDER, FamilyBudget
from auto_release import repair_merged_candidate, verdicts
from model_config import Model
from release_review import next_round
from run_pipeline import Job, PipelineError, RunPaused
from test_release_review import lean_citation_evidence  # noqa: F401


@pytest.fixture
def review(tmp_path):
    folder = tmp_path / "release-review/v1"
    (folder / "inputs").mkdir(parents=True)
    slots = {}
    for role, backend, name in (("journal", "claude", "journal-2"), ("adversarial", "codex", "adversarial-2")):
        engine = asdict(Model(backend, "fixture", "high", backend, command=(backend,)))
        slots[name] = dict(role=role, engine=json.loads(json.dumps(engine)))
    return folder, dict(version=1, review_policy=7, slots=slots, layout_limits={"paragraph_words": 8})


def forbid_provider(*args, **kwargs):
    pytest.fail("Unexpected real provider access")


def test_fake_ledger_keeps_paid_bytes_and_resumes_bound_replies(tmp_path, monkeypatch, review):
    folder, state = review
    monkeypatch.setattr("attempts.required_login", forbid_provider)
    monkeypatch.setattr("attempts.native_engine", forbid_provider)
    monkeypatch.setattr("release_review.run_command", forbid_provider)
    paid = Attempts(tmp_path, 1, 2)
    engine = Model("claude", "fixture", "high", "Anthropic")
    job = Job("release-earlier", folder, folder, "", engine, False, (), ())
    paid.invoke(job, lambda: 0)
    original = paid.path.read_bytes()
    monkeypatch.setenv(FAKE_PROVIDER, "1")
    budget = FamilyBudget({"codex": 1})
    fake = Attempts(tmp_path, 1, 2, family_budget=budget)
    rows = verdicts(folder, state, fake, {}, {"abstract"}, "layout-abstract-example", "Check the abstract.")
    assert rows["abstract"]["verdict"] == "verified"
    receipt_path = folder / "layout-abstract-example/result.json"
    receipt = json.loads(receipt_path.read_bytes())
    assert receipt["attempt"] == 2
    assert receipt["result"] == rows
    assert paid.path.read_bytes() == original
    assert [(row["id"], row["backend"], row["outcome"]) for row in fake.records()] == [
        (1, "claude", "exit 0"), (2, "codex", "exit 0")]
    assert [row["id"] for row in paid.records()] == [1]
    assert [row["id"] for row in fake.read_records(fake.fake_path)] == [2]

    token = DISPATCH_DENIED.set(True)
    try:
        replay = Attempts(tmp_path, 1, 0)
        receipt_path.unlink()
        assert verdicts(folder, state, replay, {}, {"abstract"},
                        "layout-abstract-example", "Check the abstract.") == rows
        with pytest.raises(RunPaused, match="Dispatch disabled"):
            verdicts(folder, state, replay, {}, {"abstract"}, "new-abstract", "Check the abstract.")
    finally:
        DISPATCH_DENIED.reset(token)
    monkeypatch.delenv(FAKE_PROVIDER)
    with pytest.raises(RunPaused, match="Rehearsal state requires"):
        verdicts(folder, state, Attempts(tmp_path, 1, 2), {}, {"abstract"}, "new-abstract", "Check the abstract.")


def test_merged_growth_repair_and_freeze_receipt(tmp_path, monkeypatch, review):
    folder, state = review
    parent = "First sentence.\n\nSecond sentence.\n"
    text = "First sentence gives five useful words. Second sentence gives five useful words.\n"
    path = folder / "candidate.md"
    path.write_text(text)
    frozen = folder / "inputs/manuscript.md"
    frozen.write_text(parent)
    monkeypatch.setenv(FAKE_PROVIDER, "1")
    attempts = Attempts(tmp_path, 1, 2)
    fixed = repair_merged_candidate(folder, state, {}, attempts, parent, path)
    assert fixed.read_text() == "First sentence gives five useful words.\n\nSecond sentence gives five useful words.\n"
    assert [(row["job"], row["backend"]) for row in attempts.records()] == [
        ("release-v1/auto-merged-guards", "claude")]
    digest = sha256(fixed.read_bytes()).hexdigest()
    guard = folder / "auto-merged-guards/result.json"
    verification = folder / "auto-verify-1/result.json"
    verification.parent.mkdir()
    verification.write_text(json.dumps(dict(
        packet=dict(inputs={"candidate.md": digest}), result={"abstract": {"verdict": "verified"}},
        receipts={"auto-merged-guards": sha256(guard.read_bytes()).hexdigest()},
    )))
    parent_digest = sha256(frozen.read_bytes()).hexdigest()
    state.update(manuscript_sha256=parent_digest, hashes={"manuscript.md": parent_digest})
    guard_bytes = guard.read_bytes()
    guard.write_bytes(b"{}")
    with pytest.raises(PipelineError, match="Changed independent repair verification receipt"):
        next_round(folder, state, fixed.read_bytes(), auto_verdict=verification)
    guard.write_bytes(guard_bytes)
    next_round(folder, state, fixed.read_bytes(), auto_verdict=verification)
    assert (folder.parent / "v2/inputs/manuscript.md").read_bytes() == fixed.read_bytes()


def test_fake_release_citation_with_attached_footnote(tmp_path, monkeypatch, lean_citation_evidence):
    import citation_inventory as inventory
    import review_citations as citations
    from review_history import sha, workflow

    directory = tmp_path / "release-review/v1"
    inputs = directory / "inputs"
    shutil.copytree(tmp_path / "evidence", inputs / "evidence")
    url = "https://example.org/article(part)"
    text = f"See [the article]({url})[^edition].\n\n[^edition]: Cited edition.\n"
    (inputs / "manuscript.md").write_text(text)
    hashes = {p.relative_to(inputs).as_posix(): sha(p.read_bytes()) for p in inputs.rglob("*") if p.is_file()}
    engine = Model("codex", "fixture", "high", "OpenAI", ("codex",))
    state = dict(version=1, hashes=hashes, manuscript_sha256=sha(text.encode()), lean_repository="",
                 citation_model_sha256=citations.citation_model_digest(engine), review_policy=7, settling_policy=7,
                 review_workflow=workflow(["citation-inventory"]))
    config = SimpleNamespace(settings=lambda _: engine, archive=tmp_path, disallowed_hosts=[], exclusion_text=lambda: "")
    monkeypatch.setattr(citations, "fetch_text", lambda *args, **kwargs: (
        url, "today", "The source contains the cited passage.", b"original", "text/plain", [url]))
    # Supply a real archived edition using the normal fetch and staging contract.
    review = inventory.CitationReview(directory, state, text, text, {}, None, [], [], [])
    directory.joinpath("verify-citations").mkdir()
    packet = tmp_path / "packet"
    packet.mkdir()
    review.stage(packet)
    monkeypatch.setenv(FAKE_PROVIDER, "1")
    monkeypatch.setattr("release_review.run_command", forbid_provider)
    calls = Attempts(tmp_path, 1, 2)
    citations.verify_citations(directory, state, calls, config)
    ledger = json.loads((inputs / citations.CITATIONS).read_bytes())
    rows = [row for row in ledger["citations"] if row.get("locator") == url]
    assert [(row["status"], row["quote"]) for row in rows] == [
        ("VERIFIED", "The source contains the cited passage.")]
    assert len(ledger["citations"]) == len(ledger["occurrences"])
    assert len(calls.records()) == 1
    inventory.verify_objects(directory, state, ledger)


def test_release_citation_note_is_not_a_new_citation(tmp_path, monkeypatch, lean_citation_evidence):
    import review_citations as citations
    from review_history import sha, workflow

    directory = tmp_path / "release-review/v1"
    inputs = directory / "inputs"
    shutil.copytree(tmp_path / "evidence", inputs / "evidence")
    url = "https://example.org/article"
    text = f"# Draft\n\n## Citation note\n\n- page 3 — Cited source page unreachable.\n\n## Background\n\nSee {url}.\n"
    (inputs / "manuscript.md").write_text(text)
    hashes = {p.relative_to(inputs).as_posix(): sha(p.read_bytes()) for p in inputs.rglob("*") if p.is_file()}
    engine = Model("codex", "fixture", "high", "OpenAI")
    state = dict(version=1, hashes=hashes, manuscript_sha256=sha(text.encode()), lean_repository="",
                 citation_model_sha256=citations.citation_model_digest(engine), review_policy=7, settling_policy=7,
                 auto_review=1, review_workflow=workflow(["citation-inventory"]))
    config = SimpleNamespace(settings=lambda _: engine, archive=tmp_path, disallowed_hosts=[], exclusion_text=lambda: "")
    monkeypatch.setenv(FAKE_PROVIDER, "1")
    monkeypatch.setattr(citations, "fetch_text", forbid_provider)
    attempts = Attempts(tmp_path, 1, 0)
    citations.verify_citations(directory, state, attempts, config)
    ledger = json.loads((inputs / citations.CITATIONS).read_bytes())
    assert [(row["line"], row["locator"], row["checked"]) for row in ledger["citations"]] == [
        (9, url, "Cited source page unreachable")]
    citations.verify_citations(directory, state, attempts, config)


def test_delta_rechecks_bound_automatic_resolution_without_an_edit(tmp_path, monkeypatch, review):
    from review_revision import check_delta
    from review_history import sha

    first, state = review
    second = first.with_name("v2")
    (second / "inputs").mkdir(parents=True)
    key = "v1/adversarial-1/F1"
    manuscript = "The frozen evidence contains the complete statement.\n"
    digest = sha(manuscript.encode())
    for folder in (first, second):
        (folder / "inputs/manuscript.md").write_text(manuscript)
    (first / "ADJUDICATION.md").write_text("Check the complete statement.")
    (first / "findings.json").write_text(json.dumps({key: {"observation": "Check for a dropped hypothesis."}}))
    (first / "disposition.json").write_text(json.dumps({"issues": {"hypothesis": {"state": "open", "ids": [key]}}}))
    state.update(settling_policy=7, manuscript_sha256=digest, hashes={"manuscript.md": digest})
    following = dict(state, version=2)
    (second / "round.json").write_text(json.dumps(following))
    rulings = [dict(id=key, group=key, decision="partly", classification="defect", line=1,
                    quote=manuscript.strip(), reason="Verify the printed hypotheses.")]
    history = [(first, state, rulings), (second, following, [])]
    receipt = second / "auto-verdict.json"
    receipt.write_text(json.dumps({"delta_verified_repairs": True, "verified_repairs": [key]}))
    following["auto_verdict_sha256"] = sha(receipt.read_bytes())
    monkeypatch.setenv(FAKE_PROVIDER, "1")
    assert check_delta(history, Attempts(tmp_path, 1, 1)) == ([], [])
    delta = json.loads((second / "delta/result.json").read_bytes())
    assert delta["result"]["findings"][0]["repair_quote"] == manuscript.strip()
    assert delta["packet"]["inputs"]["auto-verdict.json"] == following["auto_verdict_sha256"]
    receipt.write_text("{}")
    with pytest.raises(PipelineError, match="Changed automatic repair verification"):
        check_delta(history, Attempts(tmp_path, 1, 1))


def test_rehearsal_cannot_be_approved_for_release(tmp_path, monkeypatch):
    from package_export import approve_release, export_bundle

    monkeypatch.setenv(FAKE_PROVIDER, "1")
    Attempts(tmp_path, 1, 2)
    pipeline = SimpleNamespace(run_dir=tmp_path)
    with pytest.raises(PipelineError, match="Synthetic rehearsal results cannot be approved"):
        approve_release(pipeline, SimpleNamespace())
    with pytest.raises(PipelineError, match="Synthetic rehearsal results cannot be exported"):
        export_bundle(pipeline, SimpleNamespace(purpose="release"))


def test_layout_rehearsal_typesets_protected_notice_on_title_page(tmp_path, monkeypatch):
    import front_matter
    from layout_stage import brief_for, compile_latex, verify_candidate, write_candidate
    from manuscript_layout import limits

    if any(shutil.which(tool) is None for tool in ("pandoc", "pdflatex", "pdftotext")):
        pytest.skip("Layout rehearsal needs Pandoc and the PDF tools")
    monkeypatch.setenv(FAKE_PROVIDER, "1")
    monkeypatch.setattr("release_review.run_command", forbid_provider)
    attempts = Attempts(tmp_path, 1, 1)
    engine = Model("claude", "fixture", "high", "Anthropic")
    pipeline = SimpleNamespace(review_ledger=attempts, config=SimpleNamespace(settings=lambda _: engine))
    fields = dict(title="A short proof", short_title="Short proof", byline="Ada Author",
                  footnote="Rehearsal contact.", written_by="Prepared for the working group.",
                  companion="A companion to the source.", about="This is an explanatory note.",
                  source_disclaimer="The source supplies the complete argument.")
    original = (front_matter.heading(fields) + "\n\n**Abstract.** The identity follows by addition.\n\n"
                "## Introduction\n\n" + fields["source_disclaimer"] +
                "\n\n**Lemma 1.** The identity $n+0=n$ holds.\n"
                "\n### Worked example\n\n"
                "Begin with three objects and add no further objects. The new count is $3+0=3$. "
                "The example illustrates the identity used to keep the count unchanged.\n")
    settings = limits()
    tex = write_candidate(pipeline, brief_for(settings, fields), original)
    verify_candidate(original, tex, settings, fields)
    pdf, _ = compile_latex(tex, tmp_path)
    assert pdf.startswith(b"%PDF-")
    first_page = subprocess.check_output(
        ["pdftotext", "-f", "1", "-l", "1", str(tmp_path / "paper.pdf"), "-"], text=True)
    assert "A short proof" in first_page and "Synthetic rehearsal" in first_page and "Rehearsal contact." in first_page
    assert [row["job"] for row in attempts.records()] == ["release-layout"]
