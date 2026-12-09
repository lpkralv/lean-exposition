"""Release-boundary tests. A held row and a successful sibling share one reply."""
from pathlib import Path

import pytest


@pytest.fixture
def review(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "src/engine"))
    import review_revision
    return review_revision


@pytest.mark.parametrize("value,reason", [
    (None, "Incomplete citation evidence"),
    ({"quote": None}, "Incomplete citation evidence"),
    ({"checked": [["paragraph"]]}, "Incomplete citation evidence"),
    ({"key": ["K"]}, "Invalid or oversized"),
    ({"url": "x" * 2049}, "Invalid or oversized"),
    ({"passage": "See Lemma 2"}, "does not quote"),
    ({"quote": "Not the source."}, "could not be verified"),
    ({"status": "VERIFIED?"}, "invalid citation verdict"),
    ({"status": "VERIFIED/"}, "invalid citation verdict"),
    ({"checked": ["One", "Two"], "unused": 3}, None),
])
def test_citation_rows(review, value, reason):
    import review_citations as citations
    url = "https://source.example/paper"
    row = dict(line=1, passage="A reference.", checked="Checked.", url=url,
               quote="The source.", status="VERIFIED")
    bad = None if value is None else row | value
    result, _ = citations.validate_citations([bad, row], row["passage"], [],
                                            local_sources={url: ({"url": url}, "The source.")})
    assert result[1]["status"] == "VERIFIED"
    if reason:
        assert result[0]["status"] == "UNVERIFIABLE" and reason in result[0]["reason"]
    else:
        assert (result[0]["status"], result[0]["checked"]) == ("VERIFIED", "One\n\nTwo")
        assert "unused" not in result[0]


@pytest.mark.parametrize("bad,reason", [
    ({"id": "wrong"}, "Unknown or missing"),
    ({"verdict": None}, "Unknown scope verdict"),
    ({"verdict": "IN_SCOPE/"}, "Unknown scope verdict"),
    ({"authorization": ["Fix x"]}, "requires nonempty"),
    ({"authorization": "Fix z"}, "must quote"),
    ({"authorization": "x" * 65537}, "Oversized"),
    ({"extra": "unrequested"}, "Invalid scope verdict fields"),
    ({"verdict": "SPLIT", "new": []}, "requires nonempty"),
    ({"id": "senior-1/1", "verdict": "**IN_SCOPE**"}, None),
])
def test_scope_rows(tmp_path, monkeypatch, review, bad, reason):
    engine = dict(backend="claude", model="a", family="left")
    state = dict(slots={"journal-2": {"engine": engine}, "prose-1": {
        "engine": dict(engine, backend="codex", family="right")}})
    item = dict(id="1", verdict="IN_SCOPE", authorization="Fix x")
    rows = [item | bad, item | {"id": "2"}]

    def paid(*args, **kwargs):
        args[7](rows)
        return rows

    monkeypatch.setattr(review, "editorial", paid)
    result = review.scope_check(tmp_path, state, None, "scope", [
        dict(id=key, ruling={"edit": "Fix x here"}) for key in ("1", "2")])
    assert result["2"] == item | {"id": "2"}
    if reason:
        assert result["1"]["verdict"] == "OUT_OF_SCOPE"
        assert any(reason in r.get("reason", "") for r in result.values())
    else:
        assert result["1"] == item


@pytest.mark.parametrize("bad,reason", [
    (None, "requires nonempty"), ({"id": []}, "requires nonempty"),
    ({"old": [["word"]]}, "requires nonempty"), ({"new": None}, "Invalid exact edit"),
    ({"id": "F9"}, "no accepted ruling"), ({"old": "wrdo"}, "exactly once"),
    ({"extra": 0}, "Invalid exact edit"), ({"new": "x"*65537}, "Oversized"),
    ({"id": "prose-1/F1"}, None),
])
def test_revision_rows(review, bad, reason):
    source = "The word and number appear."
    ruling = dict(id="F1", decision="accept", line=1, quote=source)
    edit = dict(id="F1", old="word", new="term")
    rows = [None if bad is None else edit | bad, dict(id="F2", old="number", new="digit")]
    spans, held = review.select_edits(source, rows, [ruling, ruling | {"id": "F2"}])
    if reason:
        assert review.apply_spans(source, spans) == "The word and digit appear."
        assert reason in held[0]["reason"]
    else:
        assert review.apply_spans(source, spans) == "The term and digit appear."


@pytest.mark.parametrize("bad,expected", [
    (None, "Missing confirmation verdict"), ({"confirmed": None}, "Missing confirmation verdict"),
    ({"reason": [["text"]]}, "requires nonempty"), ({"reason": "x"*65537}, "Oversized"),
    ({"id": "unknown"}, "Missing finding ID"), ({"id": ["q"]}, "Missing finding ID"),
    ({"id": "journal-1/q", "reason": ["Seen", "Checked"], "extra": 1}, None),
])
def test_independent_qualification_and_edit_confirmations(review, bad, expected):
    first = dict(id="q", reason="Seen", confirmed=True)
    rows = [dict(id="q", reason="Seen") if bad is None else first | bad,
            dict(id="s", confirmed=True, reason="Independent evidence")]
    review.confirm_rows(rows, ["q", "s"])
    q = next(r for r in rows if r["id"] == "q")
    assert next(r for r in rows if r["id"] == "s")["confirmed"] is True
    if expected:
        assert q["confirmed"] is False and expected in q["reason"]
    else:
        assert (q["confirmed"], q["reason"]) == (True, "Seen\n\nChecked")


@pytest.mark.parametrize("field,value,reason", [
    ("findings", None, "Missing finding ID"),
    ("resolved", [True], "resolution for each ID"),
    ("reason", None, "requires nonempty"),
    ("id", "absent", "Unknown or missing"),
    ("findings", [[None]], "Missing finding ID"),
    ("statements", None, "Missing delta verdict"),
    ("evidence", [["checked"]], "requires nonempty"),
    ("evidence", "x"*65537, "Oversized"),
    ("checks", {}, "Missing delta check"),
    ("checks", {"invented": None}, "Unknown delta check"),
    ("edit_verdicts", [], "Missing finding ID"),
    ("id", "senior-1/F1", None),
    ("evidence", ["Checked one", "Checked two"], None),
])
def test_delta_and_statement_checks(tmp_path, monkeypatch, review, field, value, reason):
    history = []
    for version, body in enumerate(("A cat.", "A dog."), 1):
        path = tmp_path / f"v{version}"
        (path / "inputs").mkdir(parents=True)
        (path / "inputs/manuscript.md").write_text(body)
        digest = review.input_hash(path / "inputs/manuscript.md", "fixture")
        history.append((path, dict(slots={}, version=version, manuscript_sha256=digest,
                                   hashes={"manuscript.md": digest}),
                        [dict(id="F1", decision="accept")]))
    finding = dict(id="F1", resolved=True, reason="Rechecked.")
    checks = {k: dict(evidence="Checked.", passed=True) for k in
              ("statements", "fidelity", "citations", "collateral", "new_claims")}
    result = dict(findings=[finding], checks=checks,
                  edit_verdicts=[dict(id="v1-v2/1", confirmed=True, reason="Checked.")])
    if field in result:
        result[field] = value
    elif field in finding:
        finding[field] = value
    elif field == "statements":
        checks[field] = value
    else:
        checks["statements"][field] = value

    def paid(*args, **kwargs):
        args[7](result)
        return result

    monkeypatch.setattr(review, "editorial", paid)
    blockers, _ = review.check_delta(history, review.Attempts(tmp_path, 1, 0))
    if reason:
        assert any(reason in b for b in blockers)
        if field != "checks":
            assert result["checks"]["citations"] == dict(evidence="Checked.", passed=True)
    else:
        assert blockers == []
        assert result["findings"] == [dict(id="F1", resolved=True, reason="Rechecked.")]
        if field == "evidence":
            assert checks["statements"]["evidence"] == "Checked one\n\nChecked two"


@pytest.mark.parametrize("text,expected", [
    (b"## Credits ##\r\nEditors.\r\n## Other\r\n", b"## Credits ##\r\nEditors.\r\n"),
    (b"````md\n## Credits\nFake\n```\n````\n## Credits\nReal", b"## Credits\nReal"),
    (b"## Credits\n~~~\n## Other\n~~~\nEditors.", b"## Credits\n~~~\n## Other\n~~~\nEditors."),
    (b"## Credits\n<!-- a\nb -->\n### Authors", None),
    (b"~~~\n## Credits\nHidden\n~~~", None),
])
def test_credits_structure(review, text, expected):
    if expected is None:
        with pytest.raises(review.PipelineError, match="nonempty '## Credits' section"):
            review.manuscript_credits(text, "Credits")
    else:
        assert review.manuscript_credits(text, "Credits") == expected


@pytest.mark.parametrize("fixed,error", [
    (None, "Missing reader report"), ([["F1: claim"]], "Missing reader report"),
    ("F1: claim!", "changed the original"), ("F1: claim\nF3: next", "consecutively"),
    ("F1: F2: claim", None), ("```markdown\nF1: F2: claim\n```", None),
])
def test_format_repair_integrity(review, fixed, error):
    from release_review import repaired_findings
    if error:
        with pytest.raises(review.PipelineError, match=error):
            repaired_findings("Summary.\nF2: claim", fixed)
    else:
        assert repaired_findings("Summary.\nF2: claim", fixed) == "Summary.\n\nF1: F2: claim"


@pytest.mark.parametrize("verdict", ["Verdict: PASS?", "**PASS**？", "PROOF CORRECT?."])
def test_uncertain_verdict(review, verdict):
    from run_pipeline import gate_verdict
    with pytest.raises(review.PipelineError, match="must start with PASS"):
        gate_verdict(verdict)
    assert review.report_keyword("**PROOF CORRECT**.") == "PROOF CORRECT"


@pytest.mark.parametrize("side,quote,confirmed", [
    ("end", "Surviving line.", True), ("end", "Surviving line.\n", True), ("start", "Surviving line.", True),
    ("end", "Surviving", False), ("start", "line.", False),
])
def test_boundary_deletions(review, tmp_path, side, quote, confirmed):
    kept = "Surviving line.\n"
    deleted = "Every odd number is prime.\n"
    source = kept + deleted if side == "end" else deleted + kept
    tmp_path = tmp_path / "v1"
    (tmp_path / "inputs").mkdir(parents=True)
    (tmp_path / "inputs/manuscript.md").write_text(source)
    ruling = dict(id="F1", quote=deleted.strip(), line=2 if side == "end" else 1)
    assert review.RepairPassages(tmp_path, kept).confirms(ruling, kept, quote) is confirmed


@pytest.mark.parametrize("old,new,expected", [
    ("Theorem 1. Every sum vanishes.", "Theorem 1. Some sum vanishes.", "Changed theorem statement"),
    ("For every integer n the sum is zero.", "For some integer n the sum is zero.", "Changed quantified assertion"),
    ("An introduction.", "A short introduction.", None),
])
def test_statement_comparison(review, old, new, expected):
    result = review.compare_statements(old, new, "v2")
    reason = review.statement_blocker(result)
    if expected:
        assert reason.startswith(expected) and new in result["diff"]
    else:
        assert result == dict(changed=False, diff="", quantifiers_changed=False)
        assert reason is None
