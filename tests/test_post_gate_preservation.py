import json
from pathlib import Path

import pytest

from manuscript_layout import candidate_findings, limits
from run_pipeline import PipelineError



def test_guard_accepts_an_unchanged_definition_with_a_symbol_in_its_name():
    from post_gate import preservation_errors

    draft = "A graph is **$k$-regular** when every degree is $k$. **$k$-regular** means the same here.\n"
    assert preservation_errors(draft, draft) == []
    assert preservation_errors(draft, draft + "\nA further observation.\n") == []


def test_guard_accepts_a_notation_change_in_both_the_definition_and_display():
    from post_gate import preservation_errors

    before = "Define $a_s$ by the following equation.\n\n$$a_s=C+R.$$\n"
    after = r"Define $\gamma(s)$ by the following equation." "\n\n" r"$$\gamma(s)=\mathcal C+\mathcal R.$$" "\n"
    assert preservation_errors(before, after, review_revision=True) == []


def test_shorter_rewording_is_charged_for_words_cut_only():
    from post_gate import preservation_errors

    before = "The construction works.\n\n" + "Original wording " * 40 + "ends.\n"
    revised = "The construction works.\n\n" + "Revised language " * 39 + "ends.\n"
    assert preservation_errors(before, revised) == []


def test_layout_preserves_a_definition_with_typeset_accents_and_dashes():
    from layout_stage import verify_layout

    before = "A **Fréchet–Kolmogorov family** means a uniformly tight family.\n"
    after = (r"\begin{document}" "\n" r"A \textbf{Fr\'{e}chet--Kolmogorov family} means a uniformly tight family."
             "\n" r"\end{document}")
    assert verify_layout(before, after, {}) is None


def test_hungarian_double_acute_and_unicode_spell_the_same_definition():
    from layout_stage import verify_layout

    before = "An **Erdős family** means a uniformly tight family.\n"
    after = r"\begin{document}" "\n" r"An \textbf{Erd\H{o}s family} means a uniformly tight family." "\n" r"\end{document}"
    assert verify_layout(before, after, {}) is None


def test_citefinal_restores_only_the_lost_passage_and_reconciles_its_ledger(tmp_path):
    from types import SimpleNamespace
    from run_pipeline import FINAL_CITATION_HEADER, Pipeline

    previous = tmp_path / "previous/assembled-v14.md"
    previous.parent.mkdir()
    old = ("See https://example.org/old for this bound.\n\n$$x=2.$$\n\n"
           "The argument continues.\n\nSee https://example.org/sec for context.\n")
    previous.write_text(old)
    assembly = tmp_path / "assembled-v15.md"
    assembly.write_text(old.replace("See https://example.org/old for this bound.\n\n$$x=2.$$\n\n", "")
                        .replace("https://example.org/sec", "https://example.org/revised"))
    ledger = tmp_path / "citations-final.md"
    ledger.write_text(FINAL_CITATION_HEADER + "\n| --- | --- | --- | --- |\n"
                      "| 1 | Removed | https://example.org/old | Unrelated to the bound. |\n"
                      "| 3 | Replaced | https://example.org/revised | Corrected source. |\n"
                      "\nConfirmed: 0\nReplaced: 1\nRemoved: 1\nPinpoints unverified: 0\nRemaining unconfirmed: 0\n")
    job = SimpleNamespace(name="citefinal", folder=tmp_path, outputs=((ledger,), (assembly,)),
                          inputs=((previous, "previous/assembled-v14.md"),), side_concordance=False)
    runner = SimpleNamespace(config=SimpleNamespace(layout_limits={}), uses_worked_examples=lambda: False,
                             check_write_path=lambda _: None, log_gate=lambda _: None,
                             write_residue_log=lambda *_: None)
    Pipeline.clean_citefinal(runner, job, {})
    assert assembly.read_text().strip() == old.replace("https://example.org/sec", "https://example.org/revised").strip()
    assert "| 1 | Remaining unconfirmed | https://example.org/old |" in ledger.read_text()
    assert "| 7 | Replaced | https://example.org/revised | Corrected source. |" in ledger.read_text()
    assert "Removed: 0" in ledger.read_text()






def test_authorized_formula_edit_leaves_unrelated_formula_protected():
    from post_gate import require_preserved

    before = "The first bound is\n\n$$x=2.$$\n\nThe second bound is\n\n$$y=3.$$\n"
    require_preserved(before, before.replace("x=2", "x=1"), authorized={3})
    with pytest.raises(PipelineError, match="displayed formula"):
        require_preserved(before, before.replace("x=2", "x=1").replace("$$y=3.$$",""), authorized={3})


def test_review_can_check_a_replacement_display_in_its_original_passage():
    from post_gate import require_preserved

    before = "The first bound is\n\n$$\nx=2\n$$\n\nA bridge paragraph.\n\nThe second bound is\n\n$$y=3.$$\n"
    require_preserved(before, before.replace("x=2", "x=1"), review_revision=True)
    unrelated = before.replace("$$\nx=2\n$$\n\n", "") + "\nSeparate result.\n\n$$z=4.$$\n"
    with pytest.raises(PipelineError, match="displayed formula"):
        require_preserved(before, unrelated, review_revision=True)


def test_guard_rejects_short_definition_and_proposition_losses():
    from post_gate import require_preserved

    before = "Define $d$ as the first value.\n\n**Proposition 1.** The sequence is bounded.\n"
    typeset = r"\begin{document}\(d\) is used below.\end{document}"
    with pytest.raises(PipelineError, match="definition of 'd'"):
        require_preserved(before, typeset, layout=True)
    with pytest.raises(PipelineError, match="proposition 1"):
        require_preserved(before, before.replace(" The sequence is bounded.", ""))
    before = "Define $d$ as the first value with an even successor in the sequence.\n"
    with pytest.raises(PipelineError, match="definition of 'd'"):
        require_preserved(before, "Define $d$ as follows.\n")


def test_first_dagger_accepts_short_inline_or_linked_footnote():
    draft = ("# Bound\n\nA calculation follows.†\n\n"
             "## Sources and checking\n\nA dagger (†) marks material outside the checked argument.\n")
    cfg = limits({"require_first_dagger": True, "sections_per_example": 0})
    assert [r.check for r in candidate_findings(draft, cfg)] == ["first-dagger"]
    for change in ("†[^scope]", "† A dagger marks material outside the checked argument."):
        fixed = draft.replace("follows.†", f"follows.{change}") + (
            "\n[^scope]: A dagger marks material outside the checked argument.\n" if "[^scope]" in change else "")
        assert list(candidate_findings(fixed, cfg)) == []
    long_notice = "† A dagger marks material outside the checked argument " + "and its scope " * 7 + "."
    assert [r.check for r in candidate_findings(draft.replace("†", long_notice, 1), cfg)][0] == "first-dagger"



def test_retained_optional_excess_is_listed_in_review_issues(tmp_path):
    from review_settling import issues_md

    directory = tmp_path / "v1"
    (directory / "inputs").mkdir(parents=True)
    (directory / "inputs/manuscript.md").write_text("## Proof\n\nProof.\n\n"
                                                    "## Alternative proof\n\nAn optional estimate.\n")
    (directory / "round.json").write_text(json.dumps({"internal_gate": {"optional_words": {
        "layout_qualification": "evidence/internal-gate/terminal/optional-layout.txt"}}}))
    issues = issues_md(tmp_path, {"version": 1, "manuscript": "v1/inputs/manuscript.md"})
    assert "## Optional-material limitation" in issues
    assert "gate's optional-material target remains open" in issues
