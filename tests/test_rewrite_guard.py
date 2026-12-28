import pytest

from post_gate import preservation_errors
from rewrite_guard import check_rewrite, loss_candidates, statements
from run_pipeline import optional_material_counts, required_share_warning, strip_required_markers
from statement_invariance import compare


def test_paragraph_after_theorem_survives_comparison_and_mechanical_restore():
    old = "**Theorem 1.** The sum is even.\n\n**Proof.** Add equal terms.\n"
    outline = "Pair the terms to get twice the first term.\n\n"
    expanded = old.replace("**Proof.**", outline + "**Proof.**")
    tex = (r"\begin{document}\begin{theorem}The sum is even.\end{theorem}" "\n\n"
           + outline + r"\end{document}")
    assert check_rewrite(old, expanded).errors == ()
    assert list(compare(expanded, tex)) == []
    assert list(compare(old, expanded)) == []
    changed = expanded.replace("sum is even", "sum is odd")
    repair = check_rewrite(old, changed)
    assert repair.errors == ("Statement theorem 1 changed or is missing",)
    (start, end, statement), = repair.statement_repairs
    assert changed[:start] + statement + changed[end:] == expanded
    assert check_rewrite(expanded, old).errors == ("Statement theorem 1 changed or is missing",)


def test_json_manuscript_edits_refuse_deceptively_valid_tex_escapes():
    import json

    from assembly_edits import apply_edits
    from claimcheck import manuscript_claims, replacements
    from repair_batches import merge_edits
    from review_revision import select_edits

    source = "The factor is $2$."
    claim, = manuscript_claims(source)
    for tex in (r"$\frac12\theta$", r"$2\nu$", r"$\nu$"):
        raw = r'{"edits":[{"id":"C1","replacement":"The factor is ' + tex + r'."}]}'
        mangled = json.loads(raw)["edits"][0]["replacement"]
        assert replacements(raw, [claim]) == {}
        exact = {"old": source, "new": mangled}
        with pytest.raises(ValueError, match="control character|newline inside math"):
            apply_edits(source, [dict(line=1, **exact)], "chase")
        spans, refused = select_edits(source, [dict(id="F1", **exact)], [{"id": "F1", "decision": "accept"}])
        assert not spans and "in JSON text" in refused[0]["reason"]
        assert merge_edits(source, [("batch", 1, exact)], None)[0] == source
    valid = r"The factor is $\frac12\theta$." + "\n\nA separate paragraph."
    assert replacements(json.dumps({"edits": [{"id": claim.id, "replacement": valid}]}), [claim]) == {claim.id: valid}


@pytest.mark.parametrize("label", ["> **Proposition 9.**", "**Theorem.**", "> **Theorem.**",
                                    "**Main Theorem.**", "*Theorem.*", "**The theorem.**"])
def test_quoted_and_unnumbered_statement_keeps_quantifier(label):
    before = f"{label} For every pair, the conclusion holds.\n\n## Proof\n\nIt follows.\n"
    after = before.replace("every pair", "some pair")
    assert len(statements(before)) == 1
    assert check_rewrite(before, after).errors == (
        ("Statement proposition 9 changed or is missing" if "Proposition" in label else
         "Statement theorem changed or is missing"),)
    assert [row.change for row in compare(before, after)] == ["changed"]


def test_post_gate_protects_a_deleted_quoted_statement():
    statement = "> **Proposition 4.** Every integer here is positive.\n\n"
    proof = "**Proof.** The listed integers are positive.\n"
    assert preservation_errors(statement + proof, proof) == [
        "Removed proposition 4 at gated line 1 without an applicable finding"]


def test_proof_rewording_and_section_moves_leave_candidates_only():
    before = r"""**Theorem.** The sum is even.

## Equal terms

**Proof.** Apply the hypothesis to identify the summands. Hence addition gives twice the first term.

### Consequence

This multiple is divisible by two. An auxiliary parameter is $z=4$.

## Setting

Both inputs are integers.

\[s=2a\tag{1}\]
"""
    after = r"""**Theorem.** The sum is even.

## Setup

Start with two integers.

\[
\begin{aligned}
s&=2a\\
b&=b
\end{aligned}\tag{14}
\]

## Argument

**Proof.** The hypothesis makes the two summands equal, so their total is double the first. It is even. ∎
"""
    assert loss_candidates(before, before) == []
    assert check_rewrite(before, after).errors == ()
    losses = {(row["kind"], row["old"]) for row in loss_candidates(before, after)}
    assert ("prose", "This multiple is divisible by two.") in losses
    assert ("inline formula", "$z=4$") in losses


def test_definition_must_remain_even_if_its_name_is_used_elsewhere():
    definition = "A **state** is an ordered pair.\n\n"
    use = "Choose a state for the calculation.\n"
    assert check_rewrite(definition + use, use).errors == ("Missing definition of 'state' at line 1",)
    assert check_rewrite(definition + use, definition.replace("**", "") + use).errors == ()
    assert check_rewrite(definition.replace("**", "") + use, use).errors == (
        "Missing definition of 'state' at line 1",)
    qualified = r"A **price space** over \(K\) is a set carrying a price." + "\n\n"
    assert check_rewrite(qualified + "A price space occurs in the proof.\n",
                         "A price space occurs in the proof.\n").errors == (
        "Missing definition of 'price space' at line 1",)


def test_symbol_definition_can_move_into_an_inline_equation():
    old = r"Define \(X(S)=D(S)\). The argument uses \(X(S)\)."
    assert check_rewrite(old, r"Use increments \(X(S)=D(S)\) here.").errors == ()
    assert check_rewrite(old, r"The argument uses \(X(S)\).").errors == (
        "Missing definition of 'X' at line 1",)


def test_a_display_may_be_reflowed_joined_or_renumbered():
    before = r"\[a=b\tag{1}\]" + "\n\n" + r"\[c=d\tag{2}\]"
    joined = r"\[\begin{aligned}a&=b\\ c&=d\end{aligned}\tag{20}\]"
    assert check_rewrite(before, joined).errors == ()
    assert check_rewrite(before, joined.replace("c&=d", "c&=e")).errors == (
        r"Displayed formula missing at line 3: \[c=d\tag{2}\]",)


def test_displays_can_be_joined_inside_a_numbered_statement():
    prefix = "> **Proposition 1.** The following equalities hold\n> "
    separate = prefix + r"\[a=b\tag{1}\]" + "\n> " + r"\[c=d\tag{2}\]" + "\n"
    joined = prefix + r"\[\begin{aligned}a&=b\\ c&=d\end{aligned}\tag{3}\]" + "\n"
    assert check_rewrite(separate, joined).errors == ()
    assert check_rewrite(separate, joined.replace("c&=d", "c&=e")).errors[0] == (
        "Statement proposition 1 changed or is missing")


def test_unbalanced_required_marker_cannot_consume_an_optional_section():
    required = "<!-- exposition:required -->\n\nFour necessary words here.\n\n<!-- /exposition:required -->\n"
    optional = "## Optional argument\n\n" + "Surplus. " * 12 + "\n\n"
    assert optional_material_counts("<!-- exposition:required -->\n\n" + optional + required, protect_examples=True) == (14, 18)
    assert required_share_warning(required) == "Marked required exposition covers 4/4 words (100.0%, above 40%)."
    assert required_share_warning(optional + required) is None
    assert strip_required_markers(
        "<!-- exposition: required -->\n<!-- Exposition:Required -->\n"
        "Read this.\n<!-- end exposition:required -->\n") == "\n\nRead this.\n\n"


@pytest.mark.parametrize("quote", ["> ", ""])
@pytest.mark.parametrize("tail", ["", "\n**Proof.** Choose the witness.\n"])
def test_statements_protect_their_second_paragraph_across_layouts(quote, tail):
    source = (f"{quote}**Proposition 1.** The bound holds.\n"
              + (">\n" if quote else "\n")
              + f"{quote}For every pair a witness exists.\n" + tail)
    tex = (r"\begin{document}\begin{proposition}The bound holds." +
           "\n\nFor every pair a witness exists.\n" + r"\end{proposition}\end{document}")
    changed = source.replace("every pair", "some pair")
    assert list(compare(source, tex)) == []
    assert [row.category for row in compare(changed, tex)] == ["statement proposition 1"]
    assert check_rewrite(source, changed).errors == ("Statement proposition 1 changed or is missing",)
    assert check_rewrite(source, source.replace(quote + "For every pair a witness exists.\n", "")).errors


def test_added_labels_and_inline_displays_are_claim_candidates():
    from claimcheck import new_claims

    before = "**Theorem.** The sum is even.\n\n## Calculation\n\n$$s=2a$$\n"
    changed = ("**Theorem.** The sum is even.\n\n## Calculation\n\nThe expansion gives $s=2a$.\n\n"
               "**Example 1.** Adding two twos gives four.\n\n"
               "**Remark 1.** The example uses equal terms.\n\n"
               "**Theorem.** A second claim is introduced here.\n")
    assert check_rewrite(before, changed).errors == ()
    assert [row.text for row in new_claims(before, changed)] == [
        "The expansion gives $s=2a$.", "**Example 1.** Adding two twos gives four.",
        "**Remark 1.** The example uses equal terms.", "**Theorem.** A second claim is introduced here."]


def test_removed_table_row_is_an_audit_candidate():
    before = "| Case | Estimate |\n| --- | --- |\n| A | 2 |\n| B | 3 |\n"
    after = before.replace("| B | 3 |\n", "")
    assert check_rewrite(before, after).errors == ()
    assert [(row["kind"], row["old"], row["first"]) for row in loss_candidates(before, after)] == [
        ("table row", "| B | 3 |", 4)]


def test_scoped_claims_leave_the_bibliography_to_the_citation_checks():
    from claimcheck import scoped_claims

    draft = "## Setting\n\nEvery rank is an integer.\n\n## References\n\n- [S1] A. Author. A title. 2020.\n"
    texts = [item.text for item in scoped_claims("", draft)]
    assert any("integer" in text for text in texts)
    assert not any("Author" in text for text in texts)


def test_claim_split_keeps_the_dagger_with_the_preceding_sentence():
    from claimcheck import manuscript_claims
    from run_pipeline import draft_sentences

    draft = "This holds (Lemma 2).† The arrays here are not invariant. See [Taylor](https://example.org)† A last claim."
    assert [item.text for item in manuscript_claims(draft, footnote_boundaries=True)] == [
        "This holds (Lemma 2).†", "The arrays here are not invariant.",
        "See [Taylor](https://example.org)†", "A last claim.",
    ]
    assert draft_sentences(draft) == [
        ("This holds (Lemma 2).† The arrays here are not invariant.", 1, 1),
        ("See [Taylor](https://example.org)† A last claim.", 1, 1),
    ]
