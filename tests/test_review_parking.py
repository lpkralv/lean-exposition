"""Same-manuscript release review through the normal CLI and receipt gates."""
import json
import sqlite3

import pytest

from test_release_review import plan_review_run
from pathlib import Path


@pytest.mark.parametrize(("categories", "expected"), [
    (["B2"], True), (["E"], True), (["B2", "E"], True),
    (["B1", "B2"], False), (["A"], False), (["C"], False), (["D"], False),
    (["unknown", "E"], False), ([], False),
])
def test_stop_predicate(categories, expected, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "src/engine"))
    from review_parking import obligation, would_park
    rows = [obligation(str(i), c, f"check {i}", "rerun bound check") for i, c in enumerate(categories)]
    held = dict(status="held", obligations=rows, checks_complete=True, blockers=[r["blocker"] for r in rows])
    assert would_park(held) is expected
    assert would_park(dict(held, checks_complete=False)) is False
    assert would_park(dict(held, blockers=["additional unresolved check", *held["blockers"]])) is False


def test_park_retry_and_release(tmp_path, monkeypatch):
    cli, run = plan_review_run(tmp_path, monkeypatch, sections_per_example=0, workflow=("evidence-retry", "review-history"))
    cli("run", run.name)
    monkeypatch.setenv("NO_FINDINGS", "1")
    for program in (tmp_path / "bin").iterdir():
        code = program.read_text().replace('reply(result)\n', 'reply(result.replace("**PROOF CORRECT**", "Verdict missing") if os.getenv("MISSING_VERDICT") else result)\n')
        program.write_text(code)
    root = run / "release-review"
    out = cli("review", run.name, MISSING_VERDICT="1")
    assert "Parked on this manuscript" in out.stdout
    base = json.loads((root / "current.json").read_bytes())
    assert [r["category"] for r in base["obligations"]] == ["E", "E"]
    parent = root / "v1"
    draft = tmp_path / "submitted.md"
    draft.write_bytes((parent / "inputs/manuscript.md").read_bytes() + b"\nMore wording.\n")
    with sqlite3.connect(run / "attempts.sqlite") as db:
        count = db.execute("select count(*) from starts").fetchone()
        response = cli("review", run.name, "--revision", draft, check=False)
        assert response.returncode and "--revision" in response.stderr
        assert db.execute("select count(*) from starts").fetchone() == count
    assert not (root / "v2").exists()
    archived = {p:p.read_bytes() for p in parent.rglob("*") if p.is_file() and p.name != "SUMMARY.md"}
    out = cli("review", run.name, "--retry-evidence", "--call-cap", "0", check=False)
    assert "call cap" in out.stderr
    assert not (root / "active-evidence.json").exists()
    assert "Review held" in cli("status", run.name).stdout
    dest = tmp_path / "public"
    def export():
        return cli("export", run.name, "--purpose", "release", "--dest", dest, check=False)
    assert "requires a completed review" in export().stderr
    assert "Parked" in cli("review", run.name, "--retry-evidence", "--call-cap", "100", MISSING_VERDICT="1").stdout
    assert "requires a completed review" in export().stderr
    assert "ready for owner" in cli("review", run.name, "--retry-evidence").stdout
    pointer = json.loads((root / "active-evidence.json").read_bytes())
    active = run / ("review-evidence-" + pointer["generation"])
    current = json.loads((active / "current.json").read_bytes())
    assert (current["version"], current["manuscript_sha256"], current["blockers"]) == (1, base["manuscript_sha256"], [])
    assert len(list((active / "v1").glob("*/report.md"))) == 7
    assert archived == {p:p.read_bytes() for p in archived}
    assert "stale owner approval" in export().stderr
    approval = active / "v1/owner-approval.json"
    decision = json.loads(approval.read_bytes())
    import hashlib
    approval.write_text(json.dumps(dict(decision, owner_approved=True,
        disposition_sha256=hashlib.sha256((parent / "disposition.json").read_bytes()).hexdigest())))
    assert "stale owner approval" in export().stderr
    decision["owner_approved"] = True
    approval.write_text(json.dumps(decision))
    assert "current release" in export().stderr
    cli("export", run.name, "--dest", dest)
    assert (dest / "exposition.md").read_bytes() == (parent / "inputs/manuscript.md").read_bytes()
    (active / "v1/journal-2/report.md").write_text("stale verdict")
    assert "Changed generation gate receipt" in cli("status", run.name, check=False).stderr
    assert "Changed generation gate receipt" in export().stderr


def test_retry_requires_sealed_feature(tmp_path, monkeypatch):
    cli, run = plan_review_run(tmp_path, monkeypatch)
    assert "requires the evidence-retry workflow" in cli("review", run.name, "--retry-evidence", check=False).stderr
    assert not list(run.glob("review-evidence-*"))


@pytest.mark.parametrize("supported", [True, False])
def test_missing_coverage_parks_automatic_revise_only_with_bound_source(tmp_path, monkeypatch, supported):
    import subprocess
    from test_portable_cli import TOOL

    cli, run = plan_review_run(tmp_path, monkeypatch, sections_per_example=0, codex_literature=True, workflow="evidence-retry")
    # A tracked test PDF, exactly as required by --source-pdf.
    checkout = tmp_path / "source"
    checkout.mkdir()
    pdf = checkout / "paper.pdf"
    pdf.write_bytes((TOOL / "tests/fixtures" / "source-paper.pdf").read_bytes())
    def git(*args):
        return subprocess.check_output(["git", "-C", checkout, *args], text=True).strip()
    git("init", "-q")
    git("remote", "add", "origin", "https://github.com/example/source")
    git("add", "paper.pdf")
    git("-c", "user.name=Fixture", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false",
        "commit", "-qm", "Pinned fixture")
    url = f"https://github.com/example/source/blob/{git('rev-parse', 'HEAD')}/paper.pdf"
    claim = "Theorem 2 of [L] proves every sum is finite."
    draft = tmp_path / "paper.md"
    draft.write_text(f"{claim}\n\n## About this document\nTest.\n\n## References\n- [L] {url}\n")
    entry = dict(line=7, passage=f"[L] {url}", checked="Pinned edition", url=url, status="VERIFIED", quote="Pinned paper")
    monkeypatch.setenv("CITATION_ROWS", json.dumps([entry]))
    monkeypatch.setenv("EXTERNAL_REVIEW", "yes")
    monkeypatch.setenv("NO_FINDINGS", "1")
    for program in (tmp_path / "bin").iterdir():
        code = program.read_text().replace('if task.startswith("Adjudicate"):', '''
if task.startswith("Adjudicate") and os.getenv("CHECK_BINDING"):
    originals = json.loads(Path("findings.json").read_text())
    missing, = [r for r in json.loads(Path("evidence/citation-verification.json").read_text())["citations"]
                if r["status"] == "UNVERIFIABLE"]
    claim = draft.decode().splitlines()[0]
    binding = dict(reference=missing["reference"], claim=claim, edition=Path("evidence/source-paper.url").read_text(),
                   source_quote="Theorem 2. Every sum is finite.")
    reply(json.dumps([dict(id=k, group=k, classification="defect", decision="accept", line=1, quote=claim,
                           evidence="Pinned theorem and bibliography checked", contested=False,
                           reason="The claim is supported. Restore this missing verification.",
                           edit="Rebind verifier coverage on unchanged text", verifier_binding=binding) for k in originals]))
if task.startswith("Adjudicate"):''').replace('reply(result)\n', '''
if "Journal" in task and os.getenv("CHECK_BINDING"):
    result = "F1: [nonmathematical] Restore verifier coverage for the supported citation at line 1."
reply(result)
''')
        program.write_text(code)
    out = cli("review", run.name, "--manuscript", draft, "--source-pdf", pdf, CHECK_BINDING="1")
    root = run / "release-review"
    assert "Parked on this manuscript" in out.stdout
    original = json.loads((root / "current.json").read_bytes())
    assert [r["category"] for r in original["obligations"]] == ["B2", "B2", "B2"]
    assert not (root / "v1/revise").exists() and not (root / "v2").exists()
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "src/engine"))
    from review_parking import coverage_bindings
    from release_review import CITATIONS
    v1 = root / "v1"
    state = json.loads((v1 / "round.json").read_bytes())
    rulings = json.loads((v1 / "adjudicate/result.json").read_bytes())["result"]
    ledger = json.loads((v1 / "inputs" / CITATIONS).read_bytes())
    bindings = coverage_bindings(v1, state, rulings, set(), ledger)
    assert set(bindings) == {r["id"] for r in original["obligations"]}
    stale = dict(state, hashes=state["hashes"] | {CITATIONS: "0" * 64})
    assert coverage_bindings(v1, stale, rulings, set(), ledger) == {}
    assert coverage_bindings(v1, state, rulings, set(bindings), ledger) == {}
    key = original["obligations"][0]["id"]
    waiver = tmp_path / "waive.json"
    cli("owner-ruling-form", run.name, "--form", waiver, "--owner", "Editor", "--id", key, "--decision", "reject", "--reason", "Owner disputes the finding")
    assert "requires an independent retry" in cli("review", run.name, "--owner-ruling", waiver, check=False).stderr
    row = dict(line=1, passage="Theorem 2 of [L]", result="Theorem 2", url=url, checked="Claim verified",
               status="VERIFIED", quote="Theorem 2. Every sum is finite.")
    if not supported:
        row.update(status="CORRECTED", correction="Theorem 3")
    out = cli("review", run.name, "--retry-evidence", CITATION_ROWS=json.dumps([row, entry]))
    active, = run.glob("review-evidence-*")
    updated = json.loads((active / "current.json").read_bytes())
    assert updated["manuscript_sha256"] == original["manuscript_sha256"]
    if supported:
        assert updated["status"] == "ready for owner" and updated["blockers"] == []
    else:
        assert updated["status"] == "held"
        assert "B1" in [r["category"] for r in updated["obligations"]]
        assert "Parked" not in out.stdout
        assert "requires a completed parked disposition" in cli("review", run.name, "--retry-evidence", check=False).stderr
        assert "Review held" in cli("status", run.name).stdout
    assert updated["hashes"]["v1/inputs/evidence/citation-verification.json"] != original["hashes"]["v1/inputs/evidence/citation-verification.json"]


def test_retry_preserves_parent_and_reruns_delta(tmp_path, monkeypatch):
    cli, run = plan_review_run(tmp_path, monkeypatch, workflow=("collateral-check", "evidence-retry"))
    cli("run", run.name)
    for program in (tmp_path / "bin").iterdir():
        program.write_text(program.read_text().replace('reply(result)\n', '''
if not first and os.getenv("MISSING_VERDICT"):
    result = result.replace("**PROOF CORRECT**", "Verdict missing")
reply(result)
'''))
    root = run / "release-review"
    assert "Parked" in cli("review", run.name, MISSING_VERDICT="1").stdout
    v2 = root / "v2"
    base = json.loads((v2 / "disposition.json").read_bytes())
    assert base["version"] == 2 and base["checks_complete"]
    prior_delta = (v2 / "delta/result.json").read_bytes()
    assert "ready for owner" in cli("review", run.name, "--retry-evidence").stdout
    folder, = run.glob("review-evidence-*")
    current = json.loads((folder / "current.json").read_bytes())
    packet = json.loads((folder / "v2/delta/result.json").read_bytes())["packet"]
    assert packet["evidence_generation"] == current["evidence_generation"]
    assert packet["inputs"]["manuscript.md"] == base["manuscript_sha256"]
    assert (v2 / "delta/result.json").read_bytes() == prior_delta
    assert (folder / "v1/revise/outcome.json").read_bytes() == (root / "v1/revise/outcome.json").read_bytes()
    assert current["version"] == 2 and not (folder / "v3").exists()
