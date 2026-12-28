import json

import pytest

import review_settling as policy
from run_pipeline import PipelineError


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def round_data(root, n, text, rows=(), delta=(), owners=()):
    path = root / f"v{n}"
    put(path / "round.json", dict(version=n, review_policy=7, settling_policy=7))
    (path / "inputs").mkdir()
    (path / "inputs/manuscript.md").write_text(text)
    put(path / "adjudicate/result.json", dict(result=rows))
    put(path / "delta/result.json", dict(result=dict(findings=delta)))
    put(path / "disposition.json", dict(blockers=[r["id"] + ": " + r["edit"] for r in rows],
                                        qualifications=[], owner_rulings=owners))
    return path


def finding(n, name, line, quote, claim, classification="style"):
    key = f"v{n}/{name}/F1"
    return dict(id=key, group=key, line=line, quote=quote, claim=claim, reason=claim, edit=claim,
                classification=classification, decision="accept", contested=False)


def test_repair_and_ruling_survive_later_read(tmp_path):
    title = "A title chosen by the owner."
    wrong = "Lemma 1. The integer is positive."
    repaired = "Lemma 1. The integer is nonnegative."
    paper = title + "\n\n" + wrong + "\n"
    issue = finding(1, "journal", 3, wrong, "Allow the zero case.", "mathematical-error")
    other = finding(1, "senior", 3, wrong, "Allow the zero case.", "mathematical-error")
    title_issue = finding(1, "prose", 1, title, "Use a shorter title.")
    first = round_data(tmp_path, 1, paper, [issue, other, title_issue], owners=[
        dict(id=title_issue["id"], decision="reject", reason="Keep the series title.")])
    current = policy.project_history(first)
    assert current["blockers"] == ["v1/journal/F1: Allow the zero case."]
    put(first / "disposition.json", current)
    with pytest.raises(PipelineError, match="v1/journal/F1"):
        policy.preflight(first, paper.replace(title, "Other title."))
    policy.preflight(first, paper.replace(wrong, repaired))
    new_title = finding(2, "cold", 1, title, "Use a shorter title.")
    second = round_data(tmp_path, 2, paper.replace(wrong, repaired), [new_title],
                        [dict(id=i["id"], resolved=True) for i in (issue, other)])
    closed = policy.project_history(second)
    assert closed["blockers"] == []
    assert {i["resolution"] for i in closed["issues"].values()} == {"delta-confirmed", "ruled v1/prose/F1"}
    put(second / "disposition.json", closed)
    third = round_data(tmp_path, 3, "Other title.\n\n" + repaired + "\n",
                       [finding(3, "cold", 1, "Other title.", "Use a shorter title.")])
    assert policy.project_history(third)["blockers"] == ["v3/cold/F1: Use a shorter title."]


def test_unchanged_text_keeps_only_math(tmp_path):
    text = "Every nonzero real number is positive.\n"
    round_data(tmp_path, 1, text)
    path = round_data(tmp_path, 2, text, [finding(2, "proof", 1, text.strip(), "Counterexample minus one.", "mathematical-error"),
                                         finding(2, "prose", 1, text.strip(), "Reverse the word order.")])
    result = policy.project_history(path)
    assert result["blockers"] == ["v2/proof/F1: Counterexample minus one."]
    assert any(i["state"] == "suggestion" for i in result["issues"].values())


def test_moved_reference_has_one_content_key():
    line = "The construction follows [ABC, Lemma 2]."
    row = dict(reference="1:25:39:lemma 2", key="ABC", result="lemma 2")
    assert policy.citation_key(row, [line]) == policy.citation_key(dict(row, reference="2:25:39:lemma 2"), ["", line])
    assert policy.citation_key(row, [line]) != policy.citation_key(row, [line.replace("follows", "contradicts")])


def test_changed_passage_and_dependency_only(tmp_path):
    before = "Lemma 1. Every n works.\n\nWe apply Lemma 1 here.\n\nUnrelated material.\n"
    first = round_data(tmp_path, 1, before)
    assert policy.excerpts(first, before.replace("Every n", "Positive n")).splitlines()[:3] == [
        "Lemma 1. Positive n works.", "", "We apply Lemma 1 here."]
    assert "Unrelated material" not in policy.excerpts(first, before.replace("Every n", "Positive n"))


def test_note_qualifies_access_but_holds_wrong_locator(tmp_path):
    path = round_data(tmp_path, 1, "Two sources [A] and [B].\n")
    rows = [dict(reference="1:12:15:", key="A", status="UNVERIFIABLE", checked="DOI resolution blocked"),
            dict(reference="1:20:23:", key="B", status="UNVERIFIABLE", checked="Wrong locator")]
    put(path / "inputs/evidence/citation-verification.json", dict(citations=rows))
    result = policy.project(path, dict(blockers=[f"v1/citation/{r['reference']}: {r['checked']}" for r in rows]))
    blocker, = result["blockers"]
    assert blocker.endswith(": Wrong locator")
    assert policy.citation_note(rows) == "# Citation note\n\n- A — DOI resolution blocked.\n"
    correction = dict(status="CORRECTED", correction="The scan identifies Theorem 4.")
    assert policy.citation_note([*rows, correction]).endswith("- The scan identifies Theorem 4.\n")


def test_guard_lists_open_items_before_new_round(tmp_path):
    first = round_data(tmp_path, 1, "Original statement.\n")
    second = round_data(tmp_path, 2, "Edited statement.\n")
    for path in (first, second):
        put(path / "disposition.json", dict(issues={}, blockers=["named: unresolved claim"]))
    with pytest.raises(PipelineError, match="(?s)Convergence stopped.*named: unresolved claim"):
        policy.preflight(second, "Another statement.\n")
    policy.preflight(second, "Another statement.\n", resume=True)


def test_adverse_repair_needs_a_fresh_edit_at_the_passage(tmp_path):
    original = "Lemma 1. Every n works."
    attempted = "Lemma 1. All n work."
    issue = finding(1, "proof", 1, original, "Require positive n.", "mathematical-error")
    paper = original + "\n\nUnrelated paragraph.\n"
    first = round_data(tmp_path, 1, paper, [issue])
    first_result = policy.project_history(first)
    put(first / "disposition.json", first_result)
    candidate = paper.replace(original, attempted)
    second = round_data(tmp_path, 2, candidate, delta=[dict(id=issue["id"], resolved=False)])
    result = policy.project(second, dict(blockers=[issue["id"] + ": repair insufficient"]), first_result)
    put(second / "disposition.json", result)
    with pytest.raises(PipelineError, match=issue["id"]):
        policy.preflight(second, candidate.replace("Unrelated", "Other"), resume=True)
    policy.preflight(second, candidate.replace("All n", "All positive n"), resume=True)


def test_closed_issue_needs_adverse_evidence_after_edit(tmp_path):
    old = "An arbitrary n is sufficient."
    new = "Any natural n is sufficient."
    row = finding(1, "proof", 1, old, "Require positive n.", "mathematical-error")
    row.update(lean_declaration="Example.lemma", lean_quote="(hn : 0 < n)")
    first = round_data(tmp_path, 1, old, [row])
    put(first / "disposition.json", dict(blockers=[], qualifications=[]))
    second = round_data(tmp_path, 2, old, [finding(2, "proof", 1, old, row["claim"], "mathematical-error")])
    assert policy.project_history(second)["blockers"] == []
    third = round_data(tmp_path, 3, new, [dict(row, id="v3/proof/F1", group="v3/proof/F1", quote=new)])
    result = policy.project_history(third)
    assert result["blockers"] == []
    put(third / "delta/result.json", dict(result=dict(findings=[dict(id=row["id"], resolved=False)])))
    result = policy.project_history(third)
    assert result["blockers"] == ["v3/proof/F1: Require positive n."]
    assert len(result["issues"]) == 1


def test_reintroducing_a_repaired_statement_reopens_the_original_issue(tmp_path):
    wrong, right = "All natural numbers work.", "All positive natural numbers work."
    issue = finding(1, "proof", 1, wrong, "Require positive n.", "mathematical-error")
    round_data(tmp_path, 1, wrong, [issue])
    round_data(tmp_path, 2, right, delta=[dict(id=issue["id"], resolved=True)])
    third = round_data(tmp_path, 3, wrong, [finding(3, "proof", 1, wrong, issue["claim"], "mathematical-error")])
    result = policy.project_history(third)
    assert result["blockers"] == ["v3/proof/F1: Require positive n."]
    item, = result["issues"].values()
    assert item["events"][-1] == dict(version=3, state="reopened")


def test_one_optional_full_read_on_ready_candidate(tmp_path, monkeypatch):
    from test_release_review import paper_conventions, plan_review_run
    cli, run = plan_review_run(tmp_path, monkeypatch, sections_per_example=0, mixed_external=True, legacy=False)
    paper = tmp_path / "paper.md"
    paper.write_text(paper_conventions("The triangular sum follows by induction.\n\n## About this document\nGraduate seminar notes.\n"))
    cli("review", run.name, "--manuscript", paper, "--call-cap", "60", NO_FINDINGS="1")
    cli("review", run.name, "--final-read", NO_FINDINGS="1")
    result = json.loads((run / "release-review/current.json").read_bytes())
    assert (result["version"], result["status"]) == (2, "ready for owner")
    assert json.loads((run / "release-review/v2/round.json").read_bytes())["review_scope"] == "full"
    refused = cli("review", run.name, "--final-read", check=False)
    assert refused.returncode and "available once" in refused.stderr


@pytest.mark.parametrize("ruled", ["wording", "math"])
def test_ruling_closes_only_named_finding_on_shared_passage(tmp_path, ruled):
    line = "Every integer works."
    wording = finding(1, "prose", 1, line, "Use each.")
    math = finding(1, "proof", 1, line, "Require positive n.", "mathematical-error")
    named, other = (wording, math) if ruled == "wording" else (math, wording)
    dependency = finding(1, "senior", 1, line, "Uses Lemma B.", "mathematical-error")
    first = round_data(tmp_path, 1, line, [named, other, dependency], owners=[
        dict(id=named["id"], passage_sha256=policy.digest(line), decision="reject")])
    current = policy.project_history(first)
    assert current["blockers"] == [other["id"] + ": " + other["claim"], "v1/senior/F1: Uses Lemma B."]
    put(first / "disposition.json", current)
    with pytest.raises(PipelineError, match="v1/senior/F1"):
        policy.preflight(first, line)
    # Even reuse of the canonical claim does not name this mathematical finding.
    repeat = finding(2, "proof", 1, line, named["claim"], "mathematical-error")
    second = round_data(tmp_path, 2, line, [repeat])
    assert repeat["id"] + ": " + repeat["claim"] in policy.project_history(second)["blockers"]


def candidate_form(parent, paper, current, finding, line, supersedes=None):
    from review_candidate import candidate_binding, prepare_entry
    entry = dict(id=finding["id"], reason="Use the owner's approved wording.", decision="reject")
    prepare_entry(parent, current, paper, entry, line, supersedes)
    return dict(binding=candidate_binding(parent, paper), owner="Ada", entries=[entry])


def test_candidate_ruling_without_referral_names_only_one_math_finding(tmp_path):
    from review_candidate import owner_entries, file_digest
    text = "The parameter is positive."
    named = finding(1, "journal", 1, text, "Check the hypothesis.", "mathematical-error")
    other = finding(1, "proof", 1, text, named["claim"], "mathematical-error")
    parent = round_data(tmp_path, 1, text, [named, other])
    current = policy.project_history(parent)
    put(parent / "disposition.json", current)
    form = candidate_form(parent, text.encode(), current, named, 1)
    choices = owner_entries(parent, text.encode(), form, file_digest(json.dumps(form).encode()), current)
    with pytest.raises(PipelineError, match=other["id"]) as error:
        policy.preflight(parent, text, candidate_rulings=choices)
    assert named["id"] not in str(error.value)
    second = round_data(tmp_path, 2, text)
    put(second / "round.json", dict(version=2, settling_policy=7, candidate_rulings=choices))
    assert policy.project_history(second)["blockers"] == [other["id"] + ": Check the hypothesis."]
    with pytest.raises(PipelineError, match="Stale candidate"):
        owner_entries(parent, b"Other text", form, "unused", current)


def test_candidate_supersession_preserves_signed_form(tmp_path):
    from review_candidate import owner_entries, file_digest, verify_frozen_form
    text = "The approved byline."
    named = finding(1, "journal", 1, text, "Change the byline.")
    root = tmp_path / "run/release-review"
    old = dict(id=named["id"], reason="Change the text.", decision="require-fix")
    original = json.dumps(dict(owner="Ada", entries=[old])).encode()
    digest = file_digest(original)
    decisions = root.parent / "decisions"
    decisions.mkdir(parents=True)
    (decisions / digest).write_bytes(original)
    parent = round_data(root, 1, text, [named], owners=[dict(old, owner_form_sha256=digest)])
    current = policy.read_record(parent / "disposition.json")
    form = candidate_form(parent, text.encode(), current, named, 1)
    with pytest.raises(PipelineError, match="Supersession"):
        owner_entries(parent, text.encode(), form, "unused", current)
    form["entries"][0]["supersedes"] = dict(id=named["id"], owner_form_sha256="a"*64)
    with pytest.raises(PipelineError, match="Supersession"):
        owner_entries(parent, text.encode(), form, "unused", current)
    form["entries"][0]["supersedes"]["owner_form_sha256"] = digest
    raw = json.dumps(form).encode()
    (decisions / file_digest(raw)).write_bytes(raw)
    choices = owner_entries(parent, text.encode(), form, file_digest(raw), current)
    second = round_data(root, 2, text)
    state = dict(version=2, settling_policy=7, candidate_rulings=choices)
    put(second / "round.json", state)
    verify_frozen_form(second, state)
    assert policy.project_history(second)["issues"][policy.digest(text, named["claim"])]["resolution"] == "ruled v1/journal/F1"
    assert (decisions / digest).read_bytes() == original
    choices[0]["reason"] = "Someone changed the decision."
    with pytest.raises(PipelineError, match="differ from signed"):
        verify_frozen_form(second, state)


def test_operator_locator_requires_changed_quote_at_selected_line(tmp_path):
    byline = "Written by the authors"
    original = byline + "\nThe abstract used the old proof."
    revised = original.replace("old proof", "exchange argument")
    named = finding(1, "cold", 1, byline, "Explain the exchange.")
    parent = round_data(tmp_path, 1, original, [named])
    locator = dict(id=named["id"], line=2, quote="exchange argument")
    policy.preflight(parent, revised, repair_locators=[locator])
    for wrong in (dict(line=1), dict(quote="abstract"), dict(quote="missing"), dict(id="unknown")):
        with pytest.raises(PipelineError, match="locator"):
            policy.preflight(parent, revised, repair_locators=[locator | wrong])
    with pytest.raises(PipelineError, match="v1/cold/F1"):
        policy.preflight(parent, revised)


@pytest.mark.parametrize("reader_quote, resolved", [("the exchange", True), ("byline", False)])
def test_delta_reviews_the_located_repair(tmp_path, monkeypatch, reader_quote, resolved):
    import review_revision as review
    byline = "Written by the authors"
    original = byline + "\nOld abstract."
    revised = byline + "\nThe abstract explains the exchange."
    named = finding(1, "cold", 1, byline, "Explain the exchange.")
    key = named["id"]
    parent = round_data(tmp_path, 1, original, [named])
    second = round_data(tmp_path, 2, revised)
    (second / "delta/result.json").unlink()
    locator = dict(id=key, line=2, quote="the exchange")
    previous = dict(review_policy=6, version=1, manuscript_sha256="old")
    state = dict(settling_policy=7, review_policy=7, version=2, hashes={}, manuscript_sha256="new",
                 repair_locators=[locator])
    history = [(parent, previous, [named]), (second, state, [])]

    def reader(directory, state, attempts, stage, slot, prompt, files, validate, fields, **kwargs):
        if stage == "delta-quote-followup":
            pending = json.loads(files["quote-failures.json"].read_text())
            assert set(pending) == {key}
            assert "byline" in pending[key] and "the exchange" in pending[key]
            rows = [dict(id=key, resolved=False, reason="The initial quote did not establish the repair.")]
            validate(rows)
            return rows
        assert 'operator repair locations' in prompt and json.dumps(locator, sort_keys=True) in prompt
        assert 'v1/ADJUDICATION.md' in files and stage == "delta"
        packet = policy.read_record(directory / "statements.json")
        reply = dict(findings=[dict(id=key, resolved=True, reason="Checked the exchange.", repair_quote=reader_quote)],
                     checks={k: dict(passed=True, evidence="Checked the change.") for k in
                             ("statements", "fidelity", "citations", "collateral", "new_claims")},
                     edit_verdicts=[dict(id=r["id"], confirmed=True, reason="Checked.") for r in packet["edits"]])
        validate(reply)
        return reply

    monkeypatch.setattr(review, "editorial", reader)
    blockers, _ = review.check_delta(history, object())
    assert blockers == ([] if resolved else [key + ": The initial quote did not establish the repair."])
    assert f"{key} ({'resolved' if resolved else 'open'})" in (second / "DELTA.md").read_text()


def test_unconfirmed_candidate_qualification_stays_open_next_round(tmp_path):
    line = "The source was unavailable."
    named = finding(1, "journal", 1, line, "Confirm the source.")
    root = tmp_path / "review"
    first = round_data(root, 1, line, [named])
    second = round_data(root, 2, line)
    entry = dict(id=named["id"], claim=named["claim"], line=1, passage_sha256=policy.digest(line),
                 decision="accept-as-qualification", reason="Disclose the limitation.", quote=line)
    put(second / "round.json", dict(version=2, settling_policy=7, candidate_rulings=[entry]))
    record = policy.project(second, dict(blockers=[named["id"] + ": Qualification unconfirmed"],
                            qualifications=[]), policy.project_history(first))
    put(second / "disposition.json", record)
    with pytest.raises(PipelineError, match="v1/journal/F1"):
        policy.preflight(second, line)
    approved = policy.project(second, dict(blockers=[], qualifications=[named["id"] + ": " + line]),
                              policy.project_history(first))
    assert approved["issues"][policy.digest(line, named["claim"])]["resolution"] == "ruled v1/journal/F1"


def enable_acceptance(directory):
    path = directory / "round.json"
    put(path, policy.read_record(path) | {"review_workflow": {"accept_limitations": 1}})


def test_accepts_only_eligible_blockers_and_documents_all_four_classes(tmp_path):
    from manuscript_layout import formal_language
    from release_review import CITATIONS
    from review_layout import freehand_lines

    text = "# A paper\n\nThe numerical illustration.\n"
    coverage = finding(1, "journal", 3, "The numerical illustration.", "The numerical illustration") | {
        "reason": policy.SOURCE_CHECK, "edit": policy.SOURCE_CHECK, "problem": "missing-evidence",
    }
    directory = round_data(tmp_path, 1, text, [coverage])
    put(directory / "inputs" / CITATIONS, {"citations": [
        dict(reference="a", key="A", status="UNVERIFIABLE", problem="missing-evidence"),
        dict(reference="b", locator_reference="b", key="B", status="UNVERIFIABLE", checked="URL returned 404", problem="missing-evidence"),
        dict(reference="c", key="C", status="UNVERIFIABLE", checked="DOI unresolved", problem="missing-evidence"),
    ]})
    holds = ["v1/citation/a: Entry authentication missing", "v1/locator/b: Unverified locator",
             "v1/citation/c: DOI unresolved", "v1/journal/F1: Rebind verifier coverage on unchanged text"]
    obligations = [dict(id=b.partition(": ")[0], category=c, blocker=b) for b, c in
                   zip(holds, ["unknown", "unknown", "unknown", "B2"])]
    raw = dict(blockers=holds, obligations=obligations)
    legacy = policy.project(directory, raw)
    assert legacy["blockers"][:1] == [holds[-1]]
    assert len(legacy["blockers"]) == 4
    assert "accepted" not in legacy

    enable_acceptance(directory)
    current = policy.project(directory, raw)
    assert (current["status"], current["blockers"]) == ("ready for owner", [])
    assert [(r["id"], r["class"], r["first_version"]) for r in current["accepted"]] == [
        ("v1/citation/a", "bibliography", 1), ("v1/journal/F1", "coverage", 1),
        ("v1/locator/b", "locator", 1), ("v1/citation/c", "reference", 1)]
    issue, = current["issues"].values()
    assert issue["resolution"] == "accepted-limitation:coverage"
    expected = """### Limitations

The items below describe gaps in source access or citation checks. ISSUES.md records each limitation.

- Bibliography: A — entry not independently authenticated.
- Source check: The numerical illustration — the cited source was not checked against this statement.
- Locator: B — page or section locator not confirmed against a copy.
- Reference: C — source copy not checked (doi unresolved).
"""
    rows = policy.read_record(directory / "inputs" / CITATIONS)["citations"]
    note = policy.citation_note(rows, auto=True, accepted=current["accepted"])
    assert note == "# Citation note\n\n- C — DOI unresolved.\n\n" + expected
    paper = policy.with_limitations(text, current["accepted"])
    assert paper == text + "\n## Citation note\n\n" + expected
    assert policy.with_limitations(paper, current["accepted"]) == paper
    assert list(freehand_lines(paper, [])) == []
    assert list(formal_language(paper, None)) == []
    assert list(formal_language(paper + "\n## Discussion\n\nLean name `Example.theorem_name`.\n", None))
    assert list(freehand_lines(paper + "\n## Discussion\n\nThe citations were verified.\n", []))


@pytest.mark.parametrize(("detail", "row"), [
    ("missing citation metadata", {"mathematical_ids": ["math"]}),
    ("missing citation metadata", {"category": "A"}),
    ("missing citation metadata", {"contested": True}),
    ("missing citation metadata", {"correction": "Use Proposition 12"}),
    ("Apply correction to the locator", {}),
    ("wrong locator", {}),
    ("locator contradicts the source", {}),
    ("locator mismatch", {}),
    ("counterexample in the cited source", {}),
    ("false numbered statement", {}),
    ("missing hypothesis", {}),
    ("the citation does not support the assertion", {}),
    ("citation attribution uncertain", {}),
    ("citation proof unavailable", {}),
    ("citation scope unclear", {}),
    ("an attributed claim remains unconfirmed", {}),
    ("verify the hypotheses", {}),
    ("check the argument in the source", {}),
    ("find support for the citation", {}),
    ("verify what the passage supports", {}),
    ("mathematical source claim", {}),
    ("frozen lean excerpt absent", {}),
    ("incorrect locator", {}),
    ("contested locator", {}),
    ("await owner review", {"category": "D"}),
])
def test_acceptance_refuses_findings_requiring_correction(detail, row):
    assert (policy.accept_class("v2/locator/a", "Unverified locator", {"checked": "URL returned 404"}),
            policy.accept_class("v2/locator/a", "Unverified locator", {"checked": detail} | row)) == ("locator", None)


def test_correction_on_one_alias_cannot_be_accepted_through_another(tmp_path):
    from release_review import CITATIONS

    directory = round_data(tmp_path, 1, "Draft paragraph.\n")
    enable_acceptance(directory)
    put(directory / "inputs" / CITATIONS, {"citations": [
        dict(reference="a", locator_reference="b", key="A", status="UNVERIFIABLE",
             correction="Use Proposition 12"),
    ]})
    holds = ["v1/citation/a: Apply correction Use Proposition 12", "v1/locator/b: Unverified locator"]
    current = policy.project(directory, {"blockers": holds})
    assert current["status"] == "held"
    assert current["blockers"] == holds


@pytest.mark.parametrize(("counts", "stops"), [
    ([5, 5, 5], True), ([5, 6, 6], True), ([5, 5, 4], False),
    ([5, 5], False), ([0, 0, 0], False),
])
def test_convergence_open_counts(tmp_path, counts, stops):
    for n, count in enumerate(counts, 1):
        directory = round_data(tmp_path, n, "Paper")
        enable_acceptance(directory)
        put(directory / "disposition.json", {"version": n, "blockers": [f"open {i}" for i in range(count)]})
    reason = policy.not_converging(tmp_path, len(counts))
    expected = f"Open findings did not decrease in two consecutive review-and-fix rounds ({', '.join(map(str, counts))})."
    assert reason == (expected if stops else None)
    if stops:
        put(directory / "round.json", {"version": n, "review_workflow": {}})
        assert policy.not_converging(tmp_path, len(counts)) is None



@pytest.mark.parametrize(("message", "row", "expected"), [
    ("Author metadata needs checking", {}, "bibliography"),
    ("Edition receipt missing", {"kind": "edition"}, "reference"),
    ("No copy could be located", {}, "reference"),
    ("Edition formatting", {}, "bibliography"),
    ("Section 4.2 not confirmed", {}, "locator"),
    ("Entry authentication missing", {"requests": [{"kind": "bibliography"}]}, "bibliography"),
    ("Edition receipt missing", {"route": "citation-fetch"}, "reference"),
    ("Coverage record missing", {"route": "packet-completeness"}, None),
    ("Coverage record not present", {}, None),
    ("Re-fetch arXiv 2601.12345v2, no text change", {}, "reference"),
])
def test_acceptance_recognizes_evidence_routes(message, row, expected):
    assert (policy.accept_class("v2/journal/F1", message, row),
            policy.accept_class("v2/journal/F1", message, row | {"contested": True})) == (expected, None)


@pytest.mark.parametrize("detail", [
    "Theorem 3 there concerns prime gaps", "No Theorem 4.2 exists",
    "source proves only k = 2", "upper bound, not lower", "miscited", "retracted",
    "Theorem 3 there concerns prime gaps. Author metadata needs checking",
    "DOI resolution blocked. The quotation does not match the cited passage.",
    "The DOI returned HTTP 403. The source quotation or locator could not be verified.",
])
def test_citation_prefix_cannot_waive_a_substantive_objection(tmp_path, detail):
    from release_review import CITATIONS

    directory = round_data(tmp_path, 1, "Paper\n")
    enable_acceptance(directory)
    hold = f"v1/citation/3: {detail}"
    put(directory / "inputs" / CITATIONS, {"citations": [
        dict(reference="3", status="UNVERIFIABLE", checked=detail, problem="other"),
        dict(reference="4", status="UNVERIFIABLE", checked="DOI unresolved", problem="missing-evidence"),
    ]})
    current = policy.project(directory, {"blockers": [hold, "v1/citation/4: DOI unresolved"]})
    assert (current["blockers"], [row["class"] for row in current["accepted"]]) == ([hold], ["reference"])


@pytest.mark.parametrize("condition", ["owner-text", "owner-ruling", "repair-hold", "failed-repair"])
def test_required_citation_repair_cannot_be_accepted(tmp_path, condition):
    from release_review import CITATIONS

    directory = round_data(tmp_path, 1, "Paper\n")
    enable_acceptance(directory)
    key = "v1/citation/3"
    safe = f"{key}: DOI unresolved"
    raw = {"blockers": [safe, "v1/citation/4: DOI unresolved"]}
    put(directory / "inputs" / CITATIONS, {"citations": [
        dict(reference=ref, content_key=ref, status="UNVERIFIABLE", checked="DOI unresolved", problem="missing-evidence")
        for ref in ("3", "4")
    ]})
    expected = safe
    if condition == "owner-text":
        expected = f"{key}: Owner requires repair: cite the 1975 paper"
        raw["blockers"][0] = expected
    elif condition == "owner-ruling":
        raw["owner_rulings"] = [{"id": key, "decision": "require-fix"}]
    elif condition == "repair-hold":
        state = policy.read_record(directory / "round.json")
        put(directory / "round.json", state | {"repair_holds": {key: "Independent check pending"},
                                               "open_items": [safe]})
        expected = f"{key}: Independent check pending. DOI unresolved"
    else:
        expected = f"{key}: Repair not verified: DOI unresolved"
        raw["blockers"][0] = expected
    current = policy.project(directory, raw)
    assert (current["blockers"], [row["id"] for row in current["accepted"]]) == ([expected], ["v1/citation/4"])


def test_linked_paywall_cannot_classify_a_reader_objection(tmp_path):
    from release_review import CITATIONS

    passage = "The displayed inequality is reversed."
    row = finding(1, "journal", 1, passage, passage) | {"citation_reference": "3"}
    directory = round_data(tmp_path, 1, passage + "\n", [row])
    enable_acceptance(directory)
    put(directory / "inputs" / CITATIONS, {"citations": [
        dict(reference="3", key="Work", status="UNVERIFIABLE", checked="Source behind a paywall", problem="missing-evidence"),
    ]})
    hold = f"{row['id']}: {passage}"
    current = policy.project(directory, {"blockers": [hold, "v1/citation/3: Source behind a paywall"]})
    assert (current["blockers"], [r["id"] for r in current["accepted"]]) == ([hold], ["v1/citation/3"])


def test_release_routes_missing_evidence_credits_and_concordance(tmp_path):
    from citation_inventory import inventory, digest
    from review_history import encoded
    from release_review import CITATIONS

    text = "See [A, Theorem 2] for the bound.\n\n## References\n\n- [A] Author. *Book*.\n"
    quote = "See [A, Theorem 2] for the bound."
    access = finding(1, "reader", 1, quote, "Check the cited locator against the 1999 printing.", "defect") | {
        "citation_reference": "a", "reason": "The archived source does not include the cited edition.",
        "problem": "missing-evidence"}
    mismatch = finding(1, "other", 1, quote, "Correct the source binding.", "defect") | {
        "reason": "The verifier row binds the entry to an unrelated author pair.", "problem": "wrong-binding"}
    credits = finding(1, "prose", 1, quote, "Decide the credits wording.") | {
        "decision": "owner-decision", "preference": "credits"}
    directory = round_data(tmp_path, 1, text, [access, mismatch, credits])
    enable_acceptance(directory)
    data = inventory(text, text, settling=True, parser_version=2)
    occurrence = next(row for row in data["occurrences"] if row["kind"] == "pinpoint")
    (directory / "verify-citations").mkdir()
    (directory / "verify-citations/inventory.json").write_bytes(encoded(data))
    put(directory / "inputs" / CITATIONS, {"inventory_sha256": digest(data), "citations": [
        dict(reference="a", key="A", locator="Theorem 2", status="UNVERIFIABLE",
             checked="missing or ambiguous source edition", problem="missing-evidence")],
        "occurrences": [dict(id=occurrence["id"], reference="a")]})
    reports = [f"{row['id']}: {row['edit']}" for row in [access, mismatch, credits]]
    reports.extend(["v1/citation/a: missing or ambiguous source edition", "v1/concordance/2:1: Location unavailable"])
    result = policy.project(directory, {"blockers": reports})
    assert [row["id"] for row in result["accepted"]] == ["v1/citation/a", access["id"]]
    assert result["blockers"] == [reports[1]]
    assert {row["topic"] for row in result["owner_items"]} == {"credits"}
    assert [row["id"] for row in result["operational"]] == ["v1/concordance/2:1"]
    assert "not checked:" in policy.with_limitations(text, result["accepted"])


@pytest.mark.parametrize("objection", [
    "The cited theorem is false as stated",
    "is not true",
    "does not contain this theorem",
    "due to Smith, not Jones",
    "The cited lemma is wrong",
    "credits the wrong mathematician",
])
@pytest.mark.parametrize("typed", [False, True], ids=["unclassified", "explicit-contradiction"])
def test_citation_objections_stay_open_regardless_of_wording(tmp_path, objection, typed):
    from citation_inventory import digest, inventory
    from release_review import CITATIONS
    from review_history import encoded

    text = "See [A] for the attribution.\n\n## References\n\n- [A] Author. *Book*.\n"
    quote = text.splitlines()[0]
    classification = {"problem": "false-or-misattributed"} if typed else {}
    row = finding(1, "journal", 1, quote, "Verify the attribution against the cited edition.", "defect") | {
        "claim": "The attribution remains unverified", "reason": objection, "citation_reference": "a",
        **classification,
    }
    directory = round_data(tmp_path, 1, text, [row])
    enable_acceptance(directory)
    data = inventory(text, text, settling=True)
    occurrence = next(item for item in data["occurrences"] if item["kind"] == "key")
    inventory_path = directory / "verify-citations/inventory.json"
    inventory_path.parent.mkdir()
    inventory_path.write_bytes(encoded(data))
    put(directory / "inputs" / CITATIONS, {"inventory_sha256": digest(data), "citations": [
        dict(reference="a", key="A", status="UNVERIFIABLE", checked=objection, **classification)],
        "occurrences": [dict(id=occurrence["id"], reference="a")]})
    blockers = [row["id"] + ": " + row["edit"], "v1/citation/a: " + objection]
    current = policy.project(directory, {"blockers": blockers})
    assert current["status"] == "held"
    assert current["blockers"] == blockers
    assert current["accepted"] == []


def test_saved_limitation_without_valid_classification_reopens(tmp_path):
    directory = round_data(tmp_path, 1, "A paper.")
    enable_acceptance(directory)
    stale = {"key": "gap", "id": "v1/citation/3", "item": "Locator unverified",
             "class": "locator", "problem": ["missing-evidence"]}
    issue = dict(ids=[stale["id"]], state="closed", resolution="accepted-limitation:locator")
    put(directory / "disposition.json",
        dict(status="ready for owner", blockers=[], issues={"gap": issue}, accepted=[stale]))
    current = policy.project_history(directory)
    assert current["status"] == "held"
    assert current["blockers"] == ["v1/citation/3: Locator unverified (source problem classification required)."]
    assert current["issues"]["gap"]["state"] == "open"
    assert current["accepted"] == []


def test_line_movement_does_not_change_the_paper_limitation():
    from review_triage import citation_limitation

    check = dict(key="Author 1999", status="UNVERIFIABLE", checked="missing or ambiguous source edition",
                 problem="missing-evidence")
    assert citation_limitation({}, check | {"line": 87}, in_citations=True) == citation_limitation(
        {}, check | {"line": 91}, in_citations=True) == ("reference", "Author 1999, cited edition and support")


def test_missing_worker_check_stays_held_and_b2_note_names_the_source(tmp_path):
    from manuscript_layout import formal_language
    from release_review import CITATIONS
    from review_citations import MISSING_REASON

    claim = "The numbered example"
    row = finding(1, "journal", 1, claim, claim) | {"reason": policy.SOURCE_CHECK, "edit": policy.SOURCE_CHECK, "problem": "missing-evidence"}
    directory = round_data(tmp_path, 1, claim + "\n", [row])
    enable_acceptance(directory)
    put(directory / "inputs" / CITATIONS, {"citations": [
        dict(reference="3", key="Entry", status="UNVERIFIABLE", checked=MISSING_REASON, reason=MISSING_REASON),
    ]})
    holds = [f"v1/citation/3: {MISSING_REASON}", f"{row['id']}: Rebind verifier coverage on unchanged text"]
    typed = [dict(id=b.partition(": ")[0], category="B2", blocker=b) for b in holds]
    current = policy.project(directory, {"blockers": holds, "obligations": typed})
    paper = policy.with_limitations(claim + "\n", current["accepted"])
    assert (current["blockers"], [r["id"] for r in current["accepted"]]) == (holds[:1], [row["id"]])
    assert "- Source check: The numbered example — the cited source was not checked against this statement.\n" in paper
    assert list(formal_language(paper, None)) == []


@pytest.mark.parametrize("message", [
    "Source behind a paywall or cookie wall",
    "The publisher page returned HTTP 403, so the passage was not read",
    "VP26 has no URL; it could not be fetched",
])
def test_prose_about_access_is_accepted_without_waiving_content_findings(message):
    ledger = dict(status="UNVERIFIABLE", checked=message)
    substantive = message + ". Theorem 3 there concerns prime gaps."
    assert (policy.accept_class("v1/citation/3", message, ledger),
            policy.accept_class("v1/citation/3", substantive, ledger)) == ("reference", None)


def test_accepted_reader_limitation_stays_in_the_note_over_five_rounds(tmp_path):
    passage = "See the bibliography."
    text = "# Paper\n\n" + passage + "\n"
    finding_row = finding(1, "journal", 3, passage, "Author metadata needs checking") | {"problem": "missing-evidence"}
    holds = [finding_row["id"] + ": Author metadata needs checking"]
    current = {}
    for n in range(1, 6):
        rows = [finding_row] if n == 1 else []
        directory = round_data(tmp_path, n, text, rows)
        enable_acceptance(directory)
        current = policy.project(directory, {"blockers": holds if n == 1 else []}, current)
        amended = policy.with_limitations(text, current["accepted"])
        assert amended.endswith("- Bibliography: v1/journal/F1 — entry not independently authenticated.\n")
        if n > 1:
            assert amended == text
        text = amended
    assert [(r["id"], r["last_version"], r["returns"]) for r in current["accepted"]] == [
        ("v1/journal/F1", 1, 0)]


@pytest.mark.parametrize("evidence", ["silent", "verified", "confirmed repair", "changed passage"])
def test_accepted_citation_needs_evidence_to_clear(tmp_path, evidence):
    from release_review import CITATIONS

    paper = "# Paper\n\nRead the cited chapter [A].\n"
    first = round_data(tmp_path, 1, paper)
    enable_acceptance(first)
    row = dict(reference="old", content_key="same", passage="Read the cited chapter [A].", key="A",
               status="UNVERIFIABLE", checked="DOI unresolved", problem="missing-evidence")
    put(first / "inputs" / CITATIONS, {"citations": [row]})
    initial = policy.project(first, {"blockers": ["v1/citation/old: DOI unresolved"]})
    second_paper = (paper.replace("Read the cited chapter [A].", "See the new edition [B].")
                    if evidence == "changed passage" else paper)
    delta = [dict(id="v1/citation/old", resolved=True)] if evidence == "confirmed repair" else []
    second = round_data(tmp_path, 2, second_paper, delta=delta)
    enable_acceptance(second)
    if evidence == "verified":
        put(second / "inputs" / CITATIONS, {"citations": [row | {"reference": "new", "status": "VERIFIED"}]})
    current = policy.project(second, {"blockers": []}, initial)
    assert [r["id"] for r in initial["accepted"]] == ["v1/citation/old"]
    assert [r["id"] for r in current["accepted"]] == (["v1/citation/old"] if evidence == "silent" else [])


@pytest.mark.parametrize("classification", ["mathematical-error", "imprecision"])
def test_nonaccepted_finding_recurrence_uses_category_and_repair_route(tmp_path, classification):
    previous = {}
    prior_id = None
    counts = []
    for n in range(1, 5):
        passage = f"Version {n} has a distinct example."
        row = finding(n, "journal", 1, passage, f"Restore the omitted case in example {n}.", classification)
        delta = [dict(id=prior_id, resolved=True)] if prior_id else []
        directory = round_data(tmp_path, n, passage + "\n", [row], delta=delta)
        enable_acceptance(directory)
        background = [f"Unclassified gate {i}" for i in range(5 - n)]
        previous = policy.project(directory, {"blockers": [row["id"] + ": " + row["edit"], *background]}, previous)
        put(directory / "disposition.json", previous)
        counts.append(len(previous["blockers"]))
        prior_id = row["id"]
    assert counts == [5, 4, 3, 2]
    held = [r for r in previous["issues"].values() if r["state"] == "open"]
    assert [(r.get("category"), r.get("route")) for r in held] == (
        [("A", "repair")] if classification == "mathematical-error" else [(None, None)])
    assert policy.not_converging(tmp_path, 4) is None


def test_accepted_item_does_not_turn_another_repair_into_a_return(tmp_path):
    issues = {}
    for n in range(1, 5):
        directory = round_data(tmp_path, n, "Paper")
        enable_acceptance(directory)
        if n > 1:
            key = f"bibliography-{n}"
            issues[key] = dict(ids=[f"v{n-1}/citation/{key}"], state="closed", limitation_class="bibliography",
                               claim="Bibliographic metadata needs checking", resolution="delta-confirmed",
                               events=[dict(version=n-1, state="open"), dict(version=n, state="closed")])
        accepted = [dict(id="v1/citation/persistent", last_version=n, first_version=1, **{"class": "bibliography"})]
        put(directory / "disposition.json", dict(issues=issues, accepted=accepted,
                                                blockers=[f"other issue {i}" for i in range(6 - n)]))
    assert policy.not_converging(tmp_path, 4) is None
    # The same history really does stop if the remaining count goes flat.
    for n in range(2, 5):
        path = tmp_path / f"v{n}/disposition.json"
        put(path, policy.read_record(path) | {"blockers": ["one issue", "another issue"]})
    assert "did not decrease" in policy.not_converging(tmp_path, 4)


def test_accepted_source_check_clears_when_only_the_note_still_quotes_the_passage(tmp_path):
    passage = "The numbered example [A]"
    reader = finding(1, "journal", 1, passage, "The numbered example") | {
        "reason": policy.SOURCE_CHECK, "edit": policy.SOURCE_CHECK, "problem": "missing-evidence",
    }
    first = round_data(tmp_path, 1, passage + "\n", [reader])
    enable_acceptance(first)
    hold = reader["id"] + ": Rebind verifier coverage on unchanged text"
    raw = {"blockers": [hold], "obligations": [dict(id=reader["id"], category="B2", blocker=hold)]}
    accepted = policy.project(first, raw)
    with_note = policy.with_limitations(passage + "\n", accepted["accepted"])
    assert "- Source check: The numbered example" in with_note

    revised = with_note.replace(passage, "A different example", 1)
    second = round_data(tmp_path, 2, revised)
    enable_acceptance(second)
    current = policy.project(second, {"blockers": []}, accepted)
    assert current["accepted"] == []
    assert "### Limitations" not in policy.with_limitations(revised, current["accepted"])



def test_machine_typed_access_and_mismatch_are_used_after_refusals():
    key = "v1/citation/3"
    assert (policy.accept_class(key, "No edition bytes returned", {"reason_type": "access"}),
            policy.accept_class(key, "DOI unresolved", {"reason_type": "mismatch"}),
            policy.accept_class(key, "Owner requires repair: DOI unresolved", {"reason_type": "access"})) == (
                "reference", None, None)


@pytest.mark.parametrize("checked", [
    "Theorem 2 assumes characteristic zero, but the manuscript applies it over every field.",
    "The fetched PDF has no Theorem 7",
    "Missing or invalid independent source check",
])
def test_round3_locator_prefix_cannot_waive_the_check(checked):
    key = "v1/locator/3"
    blocker = "UNVERIFIABLE locator https://example.org/theorem-7"
    assert (policy.accept_class(key, blocker, {"checked": "URL returned 404"}),
            policy.accept_class(key, blocker, {"checked": checked})) == ("locator", None)


@pytest.mark.parametrize("objection", [
    "The fetched paper treats only compact spaces. The journal version could not be fetched.",
    "The theorem assumes characteristic zero, but the manuscript applies it to every field. Returned 403.",
    "Read the preprint: it gives O(n^3), not O(n^2). The journal page is behind a paywall.",
    "The author is a different person and the manuscript cites the wrong work. Could not be fetched.",
])
def test_round3_access_phrase_cannot_waive_a_substantive_sentence(objection):
    key = "v1/citation/3"
    assert (policy.accept_class(key, "URL returned 404"),
            policy.accept_class(key, objection, {"reason_type": "access"})) == ("reference", None)


@pytest.mark.parametrize(("text", "expected"), [
    ("URL returned 404", "reference"),
    ("Returned 403", "reference"),
    ("No fetchable source", "reference"),
    ('Title "Mathematical methods" confirmed. URL returned 404.', "reference"),
    ("The URL returned HTTP 404, so I could not check author, title, year, venue or support.", "reference"),
    ("No fetchable source. The cited lemma does not support the manuscript.", None),
    ("missing or ambiguous source edition", None),
])
def test_round3_narrow_access_and_checker_boilerplate(text, expected):
    assert (policy.accept_class("v1/citation/3", text),
            policy.accept_class("v1/citation/3", text, {"contested": True})) == (expected, None)


def test_round3_incidental_edit_does_not_clear_a_bibliography_limitation(tmp_path):
    body = "# Paper\n\nSee [1].\n\n## References\n\n- [1] Author. Original edition.\n"
    finding_row = finding(1, "journal", 3, "See [1].", "Author metadata needs checking") | {"problem": "missing-evidence"}
    first = round_data(tmp_path, 1, body, [finding_row])
    enable_acceptance(first)
    accepted = policy.project(first, {"blockers": [finding_row["id"] + ": Author metadata needs checking"]})
    second = round_data(tmp_path, 2, body.replace("See [1]", "See also [1]"))
    enable_acceptance(second)
    current = policy.project(second, {"blockers": []}, accepted)
    assert [row["id"] for row in current["accepted"]] == [finding_row["id"]]
    third = round_data(tmp_path, 3, body.replace("Original edition", "Corrected edition"))
    enable_acceptance(third)
    resolved = policy.project(third, {"blockers": []}, current)
    assert resolved["accepted"] == []


@pytest.mark.parametrize("ready_between", [False, True])
def test_round3_recurs_only_for_the_repaired_issue(tmp_path, ready_between):
    for same_issue in (False, True):
        root = tmp_path / str(same_issue)
        issues = {}
        for n in range(1, 8):
            directory = round_data(root, n, "Paper.")
            enable_acceptance(directory)
            if ready_between:
                saved = policy.read_record(directory / "round.json")
                saved["review_workflow"]["convergence"] = 1
                put(directory / "round.json", saved)
            identity = "same" if same_issue else f"style note {n}"
            if n % 2:
                old = issues.get(identity, {})
                issues[identity] = dict(ids=[f"v{n}/journal/F1"], state="open", claim=identity,
                                        category="C", route="repair", events=[*old.get("events", []),
                                        dict(version=n, state="reopened" if old else "open")])
            else:
                issues[current].update(state="closed", resolution="delta-confirmed")
                issues[current]["events"].append(dict(version=n, state="closed"))
            if n % 2:
                current = identity
            count = 0 if ready_between and n % 2 == 0 else 9 - n
            put(directory / "disposition.json", {"blockers": [f"Open item {i}" for i in range(count)], "issues": issues})
        if ready_between:
            assert all(policy.not_converging(root, n) is None for n in range(1, 7))
        assert policy.not_converging(root, 7) == (
            "Finding v7/journal/F1 (C/repair) returned three times after repair." if same_issue else None)
        if same_issue:
            path = root / "v2/disposition.json"
            ruled = policy.read_record(path)
            ruled["issues"]["same"]["resolution"] = "ruled by owner"
            put(path, ruled)
            assert policy.not_converging(root, 7) is None


def test_round3_refused_objection_remains_open_on_unchanged_text(tmp_path):
    paper = "# Paper\n\nAn assertion appears here.\n"
    first = round_data(tmp_path, 1, paper)
    enable_acceptance(first)
    previous = policy.project(first, {"blockers": []})
    finding_row = finding(2, "journal", 3, "An assertion appears here.", "This explanation needs an example.", "imprecision")
    second = round_data(tmp_path, 2, paper, [finding_row])
    enable_acceptance(second)
    hold = f"{finding_row['id']}: {finding_row['edit']}"
    current = policy.project(second, {"blockers": [hold]}, previous)
    assert (current["status"], current["blockers"]) == ("held", [hold])



def test_round3_changed_page_locator_clears_the_matching_limitation():
    original = "See [A, p. 14].\n\n## References\n\n- [A] Example.\n"
    citation = {"key": "A", "locator": "p. 14"}
    assert (
        policy.cited_item_changed(original, original.replace("See", "See also"), citation, ""),
        policy.cited_item_changed(original, original.replace("p. 14", "p. 15"), citation, ""),
    ) == (False, True)


def test_round4_returns_do_not_accumulate_across_repaired_issues(tmp_path):
    issues = {f"style-{i}": dict(ids=[f"v1/journal/F{i}"], state="open", category="C", route="repair",
                                events=[{"version": 1, "state": "open"}]) for i in range(1, 4)}
    for n in range(1, 6):
        directory = round_data(tmp_path, n, "Paper.")
        enable_acceptance(directory)
        for key, closed, returned in (("style-1", 2, 3), ("style-2", 3, 4), ("style-3", 4, 5)):
            issue = issues[key]
            if n == closed:
                issue.update(state="closed", resolution="delta-confirmed")
                issue["events"].append({"version": n, "state": "closed"})
            elif n == returned:
                issue.update(state="open", resolution="changed passage")
                issue["events"].append({"version": n, "state": "reopened"})
        put(directory / "disposition.json", dict(issues=issues, blockers=[f"Open {i}" for i in range(10-n)]))
    assert [policy.not_converging(tmp_path, n) for n in (3, 4, 5)] == [None, None, None]


@pytest.mark.parametrize(("revised_entry", "clears"), [
    ("- [K] Ada Lee. An example. Journal, 1982", False),
    ("- [K] Ada Lee, **An example**,\n  *Journal* (1982).", False),
    ("- [K] Ada Lee. A new example. Journal, 1982.", True),
    ("- [K] Ada Lee. An example. Journal, 1983.", True),
    ("- [K] Ada Lee. An example. Journal, 1982, pp. 14–18.", False),
    ("- [K] Ada Lee. An example. Journal, 1982. https://example.org/entry", True),
])
def test_round4_metadata_limitation_requires_substantive_entry_edit(tmp_path, revised_entry, clears):
    entry = "- [K] Ada Lee. An example. Journal, 1982."
    paper = "# Paper\n\nSee [K].\n\n## References\n\n"
    first = round_data(tmp_path, 1, paper + entry + "\n",
                       [finding(1, "journal", 3, "See [K].", "Author metadata needs checking")
                        | {"problem": "missing-evidence"}])
    enable_acceptance(first)
    current = policy.project(first, {"blockers": ["v1/journal/F1: Author metadata needs checking"]})
    second = round_data(tmp_path, 2, paper + revised_entry + "\n")
    enable_acceptance(second)
    revised = policy.project(second, {"blockers": []}, current)
    assert ([r["id"] for r in current["accepted"]], [r["id"] for r in revised["accepted"]]) == (
        ["v1/journal/F1"], [] if clears else ["v1/journal/F1"])


@pytest.mark.parametrize(("edit", "status", "blocker"), [
    ("Tighten this sentence.", "suggestion", False),
    ("Tighten the manuscript opening.", "suggestion", False),
    ("The displayed inequality is reversed.", "open", True),
    ("Verify the cited page or locator.", "open", True),
    ("Author metadata needs checking", "closed", False),
])
def test_round4_unchanged_passage_downgrades_only_ordinary_style(tmp_path, edit, status, blocker):
    paper = "# Paper\n\nAn assertion appears here.\n"
    first = round_data(tmp_path, 1, paper)
    enable_acceptance(first)
    previous = policy.project(first, {"blockers": []})
    row = finding(2, "journal", 3, "An assertion appears here.", edit)
    if status == "closed":
        row["problem"] = "missing-evidence"
    second = round_data(tmp_path, 2, paper, [row])
    enable_acceptance(second)
    hold = f"{row['id']}: {edit}"
    current = policy.project(second, {"blockers": [hold]}, previous)
    assert ([issue["state"] for issue in current["issues"].values()], current["blockers"],
            [row["class"] for row in current["accepted"]]) == (
        [status], [hold] if blocker else [], ["bibliography"] if status == "closed" else [])
    if status == "suggestion":
        repeated = finding(3, "journal", 3, "An assertion appears here.", edit)
        third = round_data(tmp_path, 3, paper, [repeated])
        enable_acceptance(third)
        result = policy.project(third, {"blockers": [f"{repeated['id']}: {edit}"]}, current)
        assert ([issue["state"] for issue in result["issues"].values()], result["blockers"]) == (
            ["suggestion"], [])


def test_round4_locator_edit_does_not_clear_bibliography_metadata(tmp_path):
    from release_review import CITATIONS

    text = "See [K, p. 14].\n\n## References\n\n- [K] Ada Lee. An example. Journal, 1982.\n"
    first = round_data(tmp_path, 1, text)
    enable_acceptance(first)
    put(first / "inputs" / CITATIONS, {"citations": [
        dict(reference="K-source", key="K", locator="p. 14", status="UNVERIFIABLE",
             checked="Metadata unconfirmed", problem="missing-evidence"),
    ]})
    hold = "v1/citation/K-source: Metadata unconfirmed"
    accepted = policy.project(first, {"blockers": [hold]})
    second = round_data(tmp_path, 2, text.replace("p. 14", "p. 15"))
    enable_acceptance(second)
    revised = policy.project(second, {"blockers": []}, accepted)
    assert ([r["id"] for r in accepted["accepted"]], [r["id"] for r in revised["accepted"]]) == (
        ["v1/citation/K-source"], ["v1/citation/K-source"])
