"""Exercise owner scope, packet permissions and immutable decisions through the CLI."""
from datetime import date, timedelta
from hashlib import sha256
import json
from pathlib import Path
import pytest

from test_release_review import paper_conventions, plan_review_run


@pytest.fixture
def owner(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "src/engine"))
    import owner_decisions
    return owner_decisions


def answer(q, text, **extra):
    return dict(id=q, owner="Editor", date="2026-01-02", basis="Private working notes",
                value=text, wording=text, status="answered", uses=["draft", "revision", "review"]) | extra


def payload(series, papers=None, **extra):
    return json.dumps(dict(schema=1, series=series, papers=papers or {}, **extra)).encode()


def test_printable_form_scope_and_permissions(owner):
    form = owner.form()
    form["series"][0].update(answer("audience", "Geographers", uses=["draft"]))
    form["papers"]["Example.root"] = [answer("audience", "Cartographers", uses=["review"])]
    raw = json.dumps(form).encode()
    paper = owner.prepare(raw, "Example.root")
    other = owner.prepare(raw, "Example.other")
    assert owner.prompt(paper, "draft") == ""
    assert owner.prompt(other, "draft").endswith("audience: Geographers")
    review = owner.prompt(paper, "review")
    assert review.endswith("audience: Cartographers")
    assert "Private working notes" not in review and "Geographers" not in review
    assert "source-reading" in owner.summary(other)
    for bad in (payload([answer("title", "A"), answer("title", "B")]),
                b'{"schema":1,"papers":{},"series":[],"series":[]}'):
        with pytest.raises(owner.PipelineError, match="duplicate"):
            owner.prepare(bad, "Example.root")


def test_dated_evidence(owner, tmp_path):
    raw = json.dumps(dict(claim="Editor checked the English proof.", issuer="Witness")).encode()
    basis = tmp_path / "record"
    basis.write_bytes(raw)
    receipt = tmp_path / "receipt.json"
    facts = dict(id="human-review", checked_by="Witness", claim="Editor checked the English proof.",
                 evidence=dict(path=str(basis), sha256=sha256(raw).hexdigest()),
                 checked_on=str(date.today()), valid_through=str(date.today()))
    def snapshot():
        data = json.dumps(facts).encode()
        receipt.write_bytes(data)
        row = answer("human-review", "Editor checked the English proof.", uses=["credits"],
                     receipt=dict(path=str(receipt), sha256=sha256(data).hexdigest()))
        return owner.prepare(payload([row]), "Root")
    doc = owner.credits(snapshot()).encode()
    assert doc == b"## About this document\n\nEditor checked the English proof.\n\n"
    owner.enforce(snapshot(), doc)
    basis.write_text("retracted")
    with pytest.raises(owner.PipelineError, match="stale human-review evidence"):
        owner.enforce(snapshot(), doc)
    basis.write_bytes(raw)
    facts["checked_on"] = facts["valid_through"] = str(date.today() - timedelta(days=1))
    with pytest.raises(owner.PipelineError, match="stale or unsupported"):
        owner.enforce(snapshot(), doc)
    row = answer("source-reading", "I read the source.")
    with pytest.raises(owner.PipelineError, match="source-reading needs independent evidence"):
        owner.enforce(owner.prepare(payload([row]), "Root"), b"I read the source.")


def test_visible_literal_fields(owner):
    snap = owner.prepare(payload([answer("title", "A title"), answer("heading", "## Details"),
                                  answer("version", "Version 2")]), "Root")
    good = "# A title\n\nVersion 2\n\n## Details\nBody."
    owner.enforce(snap, good.encode())
    for text, reason in [(good.replace("Version 2", "Version 20"), "version differs"),
                         (good.replace("Version 2", "Version 1 · Version 2"), "conflicting public version"),
                         (good.replace("# A title", "~~~\n# A title\n~~~"), "title differs"),
                         (good.replace("## Details", "<!-- ## Details -->"), "section heading")]:
        with pytest.raises(owner.PipelineError, match=reason):
            owner.enforce(snap, text.encode())


def test_opted_in_lifecycle(tmp_path, monkeypatch):
    form = tmp_path / "owner.json"
    form.write_bytes(payload([answer("version", "Edition Alpha"),
                              answer("venue", "", status="unresolved", uses=[], material=True)]))
    cli, run = plan_review_run(tmp_path, monkeypatch, sections_per_example=0, mixed_external=True, decisions=form)
    printed = json.loads(cli("owner-decisions-form").stdout)
    assert printed["series"][0]["status"] == "unresolved"
    plan = json.loads((run / "plan.json").read_bytes())
    initial = plan["owner_decisions"]
    assert plan["review_workflow"]["features"] == ["owner-decisions"]
    snapshot = json.loads((run / "decisions" / initial).read_bytes())
    assert (run / "decisions" / snapshot["form_sha256"]).read_bytes() == form.read_bytes()
    form.unlink()
    doc = tmp_path / "external.md"
    doc.write_text("# Paper\n\nEdition Alpha\n\nThe new summand completes the step.\n")
    conflict = cli("review", run.name, "--manuscript", doc, "--generate-credits",
                   "--authorship", "Unplanned credit", check=False)
    assert "conflicts with permitted credit" in conflict.stderr
    cli("review", run.name, "--manuscript", doc, "--generate-credits", NO_FINDINGS="1")
    root = run / "release-review"
    state = json.loads((root / "v1/round.json").read_bytes())
    assert state["owner_decisions"] == initial and not (run / "review-history/events").exists()
    frozen = (root / "v1/inputs/manuscript.md").read_bytes()
    assert b"Credits pending owner review." in frozen
    assert "Owner decision pending: venue" in (root / "current.json").read_text()
    assert all("version: Edition Alpha" in json.loads(s)[1] for s in (tmp_path / "calls").read_text().splitlines())
    pointer = (root / "current.json").read_bytes()
    doc.write_bytes(frozen.replace(b"Edition Alpha", b"Edition Beta"))
    refused = cli("review", run.name, "--revision", doc, check=False)
    assert "public version differs" in refused.stderr
    assert not (root / "v2").exists() and (root / "current.json").read_bytes() == pointer
    basis = tmp_path / "venue-record"
    basis.write_bytes(b"Accepted by the archive.")
    receipt = tmp_path / "venue-check.json"
    evidence = dict(path=str(basis), sha256=sha256(basis.read_bytes()).hexdigest())
    receipt.write_text(json.dumps(dict(id="venue", claim="Archive", checked_by="Editor", evidence=evidence,
                                       checked_on=str(date.today()), valid_through=str(date.today()))))
    pin = dict(path=str(receipt), sha256=sha256(receipt.read_bytes()).hexdigest())
    form.write_bytes(payload([answer("version", "Edition Beta", date="2026-01-03"),
                              answer("venue", "Archive", date="2026-01-03", receipt=pin)], supersedes=initial))
    cli("review", run.name, "--revision", doc, "--amend-owner-decisions", form, NO_FINDINGS="1")
    second = json.loads((root / "v2/round.json").read_bytes())["owner_decisions"]
    assert json.loads((run / "decisions" / second).read_bytes())["parent"] == initial
    assert frozen == (root / "v1/inputs/manuscript.md").read_bytes()
    assert "Owner decision pending: venue" not in (root / "current.json").read_text()
    refused = cli("export", run.name, "--purpose", "release", "--dest", tmp_path / "out", check=False)
    assert refused.returncode and not (tmp_path / "out").exists()
    cli("export", run.name, "--dest", tmp_path / "reading")
    assert (tmp_path / "reading/exposition.md").read_bytes() == doc.read_bytes()
    basis.write_bytes(b"Withdrawn")
    assert "stale venue evidence" in cli("export", run.name, "--dest", tmp_path / "stale", check=False).stderr
    assert not (tmp_path / "stale").exists()
    p = run / "decisions" / second
    p.chmod(0o600)
    p.write_bytes(b"{}")
    assert "changed frozen decision" in cli("status", run.name, check=False).stderr


def test_governed_revision_and_credit_omission(tmp_path, monkeypatch):
    decisions = tmp_path / "form.json"
    decisions.write_bytes(payload([answer("literature", "Retain the present comparison.",
                                          forbidden=["at index n+1"]),
                                  answer("credits", "Drop the drafting attributions.", value="omit")]))
    cli, run = plan_review_run(tmp_path, monkeypatch, sections_per_example=0, decisions=decisions)
    cli("run", run.name)
    assembled = (run / "jobs/Example.tri_twice-credits/assembled.md").read_bytes()
    assert b"Specific credits omitted by request." in assembled
    assert b"Models configured for this run:" not in assembled
    cli("review", run.name)
    root = run / "release-review"
    current = json.loads((root / "current.json").read_bytes())
    assert current["status"] == "held" and current["version"] == 1
    assert any("Governed revision held" in reason and "forbidden literature" in reason for reason in current["blockers"])
    assert (root / current["manuscript"]).read_bytes() == assembled and not (root / "v2").exists()
    packet = json.loads((root / "v1/revise/result.json").read_bytes())["packet"]
    assert "literature: Retain the present comparison." in packet["prompt"]
    assert packet["owner_decisions"] == json.loads((run / "plan.json").read_bytes())["owner_decisions"]

    decisions.write_bytes(payload([answer("literature", "Include the geometric comparison.", date="2026-01-03")],
                                  supersedes=packet["owner_decisions"]))
    cli("review", run.name, "--revision", root / current["manuscript"], "--amend-owner-decisions", decisions,
        NO_FINDINGS="1")
    cli("run", run.name)
    writer = run / "jobs/Example.tri_twice-writer"
    assert "literature: Include the geometric comparison." in (writer / "TASK.md").read_text()
    second = json.loads((root / "v2/round.json").read_bytes())["owner_decisions"]
    assert second == json.loads((writer / "step-manifest.json").read_bytes())["owner_decisions"]


def test_companion_and_edition_checks(owner, tmp_path):
    row = answer("companions", "A title only.", value="title-only", titles=["The other paper"])
    snap = owner.prepare(payload([row]), "Root")
    with pytest.raises(owner.DecisionHold, match="missing or linked"):
        owner.enforce(snap, b"[The other paper](https://example.org/paper)")
    with pytest.raises(owner.DecisionHold, match="needs independent evidence"):
        owner.enforce(snap, b"The other paper (unavailable).")
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (evidence / "source-paper.pdf").write_bytes(b"edition B")
    (evidence / "source-paper.url").write_text("edition A")
    edition = answer("source-edition", "edition A", pdf_sha256=sha256(b"edition A").hexdigest())
    with pytest.raises(owner.DecisionHold, match="pinned edition differs"):
        owner.enforce(owner.prepare(payload([edition]), "Root"), b"Manuscript", tmp_path)


def test_conversation_to_frozen_plan_and_amended_review(tmp_path, monkeypatch):
    """Exercise confirmed answers with the CLI and a full local release panel."""
    from test_portable_cli import TOOL, invoke

    form = tmp_path / "series.json"
    def before(*args):
        return invoke(TOOL / "scripts/lean-exposition", tmp_path, tmp_path / "state", *args)

    root = "Example.tri_twice"
    series = ["--root", root, "--form", form]
    assert "audience:" in before("owner-questions", *series, "--question", "audience").stdout
    before("owner-answer", *series, "--series", "--owner", "Editor", "--question", "audience",
           "--wording", "a graduate seminar", "--use", "review", "--use", "draft")
    assert not before("owner-questions", "--root", "Example.other", "--form", form, "--question", "audience").stdout
    before("owner-answer", *series, "--owner", "Editor", "--question", "literature",
           "--wording", "Defer comparisons.", "--use", "review")

    cli, run = plan_review_run(tmp_path, monkeypatch, sections_per_example=0, mixed_external=True, decisions=form, legacy=False)
    plan = json.loads((run / "plan.json").read_bytes())
    assert set(plan["review_workflow"]["features"]) == {
        "review-history", "owner-decisions", "citation-inventory", "stable-prefixes", "collateral-check", "evidence-retry"}
    assert "Version limit:" not in cli("status", run.name).stdout
    doc = tmp_path / "paper.md"
    doc.write_text(paper_conventions("# A sum\n\n## About this document\n\nSeminar notes.\n"))
    cli("review", run.name, "--manuscript", doc, "--call-cap", "70", NO_FINDINGS="1")
    assert "Defer comparisons." in (run / "release-review/v1/journal-1/TASK.md").read_text()

    amendment = tmp_path / "amendment.json"
    assert not cli("owner-questions", run.name, "--question", "literature").stdout
    assert "title:" in cli("owner-questions", run.name, "--question", "title").stdout
    cli("owner-answer", run.name, "--form", amendment, "--owner", "Editor", "--question", "literature",
        "--wording", "Compare only the recurrence.", "--use", "review")
    cli("review", run.name, "--revision", doc, "--amend-owner-decisions", amendment, NO_FINDINGS="1")
    v2 = run / "release-review/v2"
    frozen = json.loads((v2 / "round.json").read_bytes())["owner_decisions"]
    snapshot = json.loads((run / "decisions" / frozen).read_bytes())
    assert snapshot["parent"] == plan["owner_decisions"]
    assert snapshot["answers"]["literature"]["confirmed_at"]
    assert (run / "decisions" / snapshot["form_sha256"]).read_bytes() == amendment.read_bytes()
    assert "Compare only the recurrence." in (v2 / "journal-1/TASK.md").read_text()
    assert all((run / file).is_file() for file in ("SUMMARY.md", "NOTES.md"))



def test_review_version_limit_preserves_reviewed_bytes(tmp_path, monkeypatch):
    cli, run = plan_review_run(tmp_path, monkeypatch, sections_per_example=0, mixed_external=True, legacy=False,
                               plan_options=("--max-rounds", "1"))
    paper = tmp_path / "draft.md"
    paper.write_text(paper_conventions("# Note\n\n## About this document\n\nSeminar.\n"))
    cli("review", run.name, "--manuscript", paper, "--call-cap", "30", NO_FINDINGS="1")
    current = run / "release-review/current.json"
    before = current.read_bytes()
    calls = (tmp_path / "calls").read_bytes()
    paper.write_text(paper.read_text().replace("# Note", "# Revised note"))
    rejected = cli("review", run.name, "--revision", paper, check=False)
    assert rejected.returncode and "round limit (1)" in rejected.stderr
    assert current.read_bytes() == before and (tmp_path / "calls").read_bytes() == calls
    assert not (run / "release-review/v2").exists()
