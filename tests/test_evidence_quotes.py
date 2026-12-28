import json

import pytest

import auto_release
from run_pipeline import PipelineError, RunPaused
from text_match import AnchorResolver


def test_batch_verification_keeps_peers_and_requeues_only_bad_evidence(tmp_path, monkeypatch):
    note = "- Buneman, 1974 — Cited source page unreachable."
    matcher = AnchorResolver("## Citation note\n\n" + note)
    failed = "v1/journal-1/F28"
    peer = "v1/journal-2/F32"
    lean = "v1/adversarial-1/F1"
    lean_path = tmp_path / "Root.lean"
    lean_path.write_text("-- The bound is 42.\n")
    rows = {
        failed: dict(verdict="verified", reason="Has a citation note.",
                     qualification=note.replace("1974", "1975")),
        peer: dict(verdict="verified", reason="Has a citation note.",
                   qualification=note.replace("- ", "• ", 1).replace("—", "–")),
        lean: dict(verdict="verified", reason="Supports the bound.",
                   lean=dict(file="Root.lean", quote="The bound  is 42!")),
    }
    state = {"slots": {"journal-2": {"engine": {"backend": "claude"}},
                       "adversarial-2": {"engine": {"backend": "codex"}}}}
    stage = "auto-verify-batch-001"
    sent = []

    def editorial(directory, state, attempts, stage, reader, prompt, files, validate, fields, **opts):
        folder = directory / stage
        folder.mkdir(exist_ok=True)
        receipt = folder / "result.json"
        if receipt.exists():
            result = json.loads(receipt.read_text())
        elif stage.endswith("-quote-followup"):
            sent.append(json.loads(files["quote-failures.json"].read_text()))
            assert opts["allow_retry"] is False
            result = {failed: dict(rows[failed], qualification=note)}
        else:
            sent.append(list(rows))
            result = rows
        validate(result)
        receipt.write_text(json.dumps(result))
        return result

    def qualification(key, row):
        if quote := row.get("qualification"):
            if not matcher.matches(quote):
                return matcher.diagnostic(key, quote, label="qualification")

    monkeypatch.setattr(auto_release, "editorial", editorial)

    def verify(check_budget):
        return auto_release.verdicts(tmp_path, state, None, {"Root.lean": lean_path}, rows, stage,
                                     "Verify the findings.", math_ids={lean}, qualification=qualification,
                                     check_budget=check_budget)

    def paused():
        raise RunPaused("cap reached")

    with pytest.raises(RunPaused, match="cap reached"):
        verify(paused)
    assert sent == [[failed, peer, lean]]
    assert json.loads((tmp_path / stage / "result.json").read_text())[peer] == rows[peer]
    result = verify(lambda: None)
    assert result == rows | {failed: dict(rows[failed], qualification=note)}
    assert set(sent[1]) == {failed}
    assert "1975" in sent[1][failed] and note in sent[1][failed]
    assert verify(lambda: None) == result and len(sent) == 2


@pytest.mark.parametrize("quote, accepted", [
    ("• Buneman, １９７４ – Cited source page unreachable!", True),
    ("- Buneman, 1975 — Cited source page unreachable.", False),
    ("- Buneman, 1974 — Cited source page reachable.", False),
    ("- Buneman; 1974 — Cited source page unreachable!!", False),
])
def test_frozen_edition_quote_requires_the_same_words_and_numbers(quote, accepted):
    from citation_inventory import edition_quote_span

    source = "=== PDF page 1 ===\n- Buneman, 1974 — Cited source page unreachable.\n"
    edition = {"media": "application/pdf"}
    span = edition_quote_span(source, edition, "https://example.org/source#page=1", dict(quote=quote, page=1))
    if accepted:
        assert source[slice(*span)] == "- Buneman, 1974 — Cited source page unreachable."
    else:
        assert span is None
    assert edition_quote_span(source, edition, "https://example.org/source#page=2", dict(quote=quote, page=1)) is None


def test_anchored_edits_use_actual_candidate_characters():
    from assembly_edits import apply_edits
    from auto_gate import apply_prescriptions
    from review_revision import exact_bounds

    source = "The bound — 42.\n"
    good = "The  bound – 42!"
    bad = "The bound — 43."
    for quote, expected in [(good, True), (bad, False)]:
        edit = dict(id="F1", old=quote, new="The bound — 44.")
        if expected:
            assert apply_edits(source, [dict(line=1, old=quote, new=edit["new"])], "chase") == "The bound — 44.\n"
            assert apply_prescriptions(source, {"F1": edit}) == "The bound — 44.\n"
            assert exact_bounds(source, edit, {"F1"}) == (0, len(source) - 1)
        else:
            with pytest.raises(ValueError, match="43.*Nearest candidate span.*42"):
                apply_edits(source, [dict(line=1, old=quote, new=edit["new"])], "chase")
            for validate in (lambda: apply_prescriptions(source, {"F1": edit}),
                             lambda: exact_bounds(source, edit, {"F1"})):
                with pytest.raises(PipelineError, match="F1.*43.*Nearest candidate span.*42"):
                    validate()


def test_collateral_hold_identifies_the_bad_item():
    from review_collateral import validate_rows

    targets = {"applied/1": {"after": "The bound — 42."}, "applied/2": {"after": "The bound is 18."}}
    rows = [{"id": key, "status": "supported", "reason": "Bound is documented", "anchor": anchor}
            for key, anchor in [("applied/1", "The bound – 42!"), ("applied/2", "The bound is 19.")]]
    rejected = validate_rows(rows, targets, "", collect=True)
    assert set(rejected) == {"applied/2"}
    assert "The bound is 19." in rejected["applied/2"] and "The bound is 18." in rejected["applied/2"]


def test_reader_and_candidate_quotes_keep_local_coordinates():
    from review_quotes import quote_regions
    from review_candidate import verify_locators

    text = "The bound — 42."
    variant = "The  bound – 42!"
    changed = variant.replace("42", "43")
    assert quote_regions([text], 1, variant) == [(1, 0, len(text))]
    assert quote_regions([text], 1, changed) == []
    row = dict(id="F1", line=1, quote=variant)
    assert verify_locators("The bound — 41.", text, [row]) == {"F1": row}
    with pytest.raises(PipelineError, match="F1.*43.*Nearest candidate span.*42"):
        verify_locators("The bound — 41.", text, [dict(row, quote=changed)])


def test_adjudicator_binds_the_quote_to_its_indexed_lean_declaration(tmp_path):
    from review_revision import check_math_evidence
    from run_pipeline import input_hash

    path = tmp_path / "inputs/evidence/source/Root.lean"
    path.parent.mkdir(parents=True)
    path.write_text("theorem Root : 42 = 42 := rfl\n")
    path.parents[1].joinpath("coverage.json").write_text(json.dumps(
        {"declarations": {"Root": {"file": "Root.lean", "lines": [1, 1]}}}))
    state = {"hashes": {"evidence/source/Root.lean": input_hash(path, "fixture")}}
    row = dict(id="F1", decision="accept", contested=False, line=1, quote="The bound is 42!",
               lean_declaration="Root", lean_quote="theorem  Root : ４２ = 42 := rfl")
    check_math_evidence(row, tmp_path, state, ["The bound is 42."])
    with pytest.raises(PipelineError, match="F1.*43.*Nearest candidate span.*42"):
        check_math_evidence(dict(row, lean_quote=row["lean_quote"].replace("42", "43")),
                            tmp_path, state, ["The bound is 42."])


def test_legacy_citation_rows_bind_actual_passage_and_frozen_source():
    from review_citations import validate_citations

    url = "https://example.org/result"
    manuscript = "[K], Theorem 2 — a result."
    local_sources = {url: ({"url": url}, "Theorem 2 — the bound is 42.")}
    row = dict(line=1, column=1, passage="[K], Theorem 2 – a result!", url=url,
               checked="Read the cited result.", result="Theorem 2", quote="Theorem 2 – the bound is 42!",
               status="VERIFIED")
    passed, _ = validate_citations([row], manuscript, (), local_sources=local_sources, scoped=True)
    assert (passed[0]["reference"], passed[0]["status"]) == ("1:0:26:theorem 2", "VERIFIED")
    wrong, _ = validate_citations([dict(row, passage=row["passage"].replace("Theorem 2", "Theorem 3"))],
                                  manuscript, (), local_sources=local_sources, scoped=True)
    assert wrong[0]["status"] == "UNVERIFIABLE"
    assert "Theorem 3" in wrong[0]["reason"] and "Theorem 2" in wrong[0]["reason"]
    wrong_source, _ = validate_citations([dict(row, quote=row["quote"].replace("42", "43"))],
                                         manuscript, (), local_sources=local_sources, scoped=True)
    assert wrong_source[0]["status"] == "UNVERIFIABLE"


def test_optional_gatefix_preserves_repairs_with_a_bad_peer_anchor():
    from run_pipeline import GatefixLoss, apply_gatefix_loss_repairs

    text = "The bound is 42. The remaining estimate is independent."
    items = {1: GatefixLoss("The bound is 42.", 1, 1, match="The bound is 42."),
             2: GatefixLoss("The remaining estimate is independent.", 2, 2)}
    rows = [dict(item=1, action="restore", anchor="The bound  is 42!", mode="replace_anchor",
                 text="The bound is 42 by the preceding argument."),
            dict(item=2, action="restore", anchor="The bound is 43.", mode="insert_after",
                 text="The estimate is independent.")]
    candidate, edits, verdicts, warnings = apply_gatefix_loss_repairs(text, rows, items, [], {}, text)
    assert candidate == "The bound is 42 by the preceding argument. The remaining estimate is independent."
    assert len(edits) == 1 and verdicts[1] == "restored"
    assert "loss 2" in warnings[0] and "43" in warnings[0] and "42" in warnings[0]


def test_qualification_preflight_sends_only_visible_disclosures(tmp_path, monkeypatch):
    import review_revision as review

    v1 = tmp_path / "v1"
    (v1 / "inputs").mkdir(parents=True)
    (v1 / "inputs/manuscript.md").write_text("## Citation note\n\n- Source, 1974 — page unavailable.\n")
    rows = [dict(id="v1/F1", quote="• Source, 1974 – page unavailable!", reason="Access"),
            dict(id="v1/F2", quote="• Source, 1975 – page unavailable!", reason="Access")]
    monkeypatch.setattr(review, "independent_reader", lambda state: "adversarial-2")

    def editorial(directory, state, attempts, stage, reader, prompt, files, validate, fields):
        assert "v1/F1" in prompt and "v1/F2" not in prompt
        result = [dict(id="v1/F1", confirmed=True, reason="Disclosure is visible.")]
        validate(result)
        path = directory / stage / "result.json"
        path.parent.mkdir()
        path.write_text(json.dumps(result))
        return result

    monkeypatch.setattr(review, "editorial", editorial)
    held, confirmed, receipts = review.check_qualifications(v1, {"hashes": {}}, None, rows)
    assert len(held) == 1 and "v1/F2" in held[0] and "1975" in held[0] and "1974" in held[0]
    assert confirmed == ["v1/F1: • Source, 1974 – page unavailable!"] and len(receipts) == 1


def test_nested_anchor_does_not_discard_the_outer_punctuation_change():
    from repair_merge import Patch, mechanical

    parent = "The red — fox saw rain."
    inner = (parent.index("red"), parent.index("fox") + len("fox"))
    outer = Patch(0, len(parent), "A red – fox saw rain.", (("001", 1),))
    nested = Patch(*inner, "blue — fox", (("002", 1),))
    patch, records = mechanical(parent, [outer, nested])
    assert patch.new == "A blue – fox saw rain."
    assert records[0]["edits"] == [{"batch": "001", "edit": 1}, {"batch": "002", "edit": 1}]
