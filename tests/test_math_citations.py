"""Regression tests for mathematical citations."""
import pytest

from citation_inventory import inventory
import review_settling as settling


def test_inventory_keeps_real_citation_after_interval_and_display_math():
    manuscript = r"""There exist an integer \(\mu\ge2\) and a real \(s\ge1\).
   \[
      \sqrt{\mathcal E_\mu(w)}\le s\sqrt{\mathcal E_1(w)}.
   \]
This makes \([1,\mu)\) nonempty. The quantum functionals in [C1] are constructed over the complex numbers.

Write the fibers as \([x,u]\), \([y,v]\) with common length \(\ell\).
The squared-distance convexity bound at these points is the Bruhat–Tits CN comparison in its interpolation form [C3].

## References

- [C1] Matthias Christandl, Péter Vrana, and Jeroen Zuiddam. *Universal points in the asymptotic spectrum of tensors*. Journal of the American Mathematical Society 36, 2023.
- [C3] Miroslav Bacak. *Old and new challenges in Hadamard spaces*. arXiv:1807.01355, 2018.
"""
    rows = inventory(manuscript, manuscript, settling=True)["occurrences"]
    assert [(r["kind"], r["key"], r["line"]) for r in rows] == [
        ("key", "C1", 5), ("key", "C3", 8), ("bibliography", "C1", 12), ("bibliography", "C3", 13)
    ]
    assert rows[0]["passage"] == "[C1]"
    assert rows[1]["urls"] == rows[3]["urls"] == ["https://arxiv.org/pdf/1807.01355"]
    assert rows[0]["hold"] == "missing or ambiguous source edition"


@pytest.mark.parametrize("body", [
    r"See \[K, Theorem 2\].",
    "It costs $5 today. See [K, Theorem 2] for the estimate in US$ terms.",
    "It costs US$5 today. See [K, Theorem 2] before paying $10 tomorrow.",
    "It costs $5 today. See [K, Theorem 2] for the bound $x$.",
    "It costs $5. See [K, Theorem 2] for the bound y$.",
    "An unmatched $x\r\n \t\r\nSee [K, Theorem 2] followed by y$.",
])
def test_inventory_keeps_citations_near_math_delimiters(body):
    manuscript = body + "\n\nCompare $[x,y]R$, $5[x,y]$, and $5 x[x,y]$.\n\n## References\n- [K] Author. *Book*.\n"
    rows = inventory(manuscript, manuscript, settling=True)["occurrences"]
    assert [(r["kind"], r["key"], r["locator"]) for r in rows] == [
        ("key", "K", ""), ("pinpoint", "K", "Theorem 2"), ("bibliography", "K", "")
    ]
    assert manuscript[slice(*rows[1]["locator_span"])] == "Theorem 2"


def test_inventory_keeps_citation_after_a_dollar_in_code():
    manuscript = ("Run `echo $HOME` first. By [K, Theorem 2] we get x$ and $y$.\n\n"
                  "## References\n- [K] Author. *Book*.\n")
    rows = inventory(manuscript, manuscript, settling=True)["occurrences"]
    assert [(r["kind"], r["key"], r["locator"]) for r in rows] == [
        ("key", "K", ""), ("pinpoint", "K", "Theorem 2"), ("bibliography", "K", "")
    ]
    assert manuscript[slice(*rows[1]["locator_span"])] == "Theorem 2"
    archived = inventory(manuscript, manuscript, settling=True, parser_version=1)
    assert [(r["kind"], r["key"]) for r in archived["occurrences"]] == [("bibliography", "K")]


def test_inventory_keeps_pinpoints_inside_references():
    manuscript = ("## References\n\n- [VP26] Author. *Paper*. arXiv:2601.00001. Cited as VP26.\n"
                  "  Build note uses [VP26, Appendix Q, Table 3, p. 67].\n"
                  "  Another build note cites VP26, §C.5, p. 28.\n")
    rows = inventory(manuscript, manuscript, settling=True, parser_version=2)["occurrences"]
    assert [(r["kind"], r["key"], r["locator"], r["line"]) for r in rows] == [
        ("bibliography", "VP26", "", 3), ("key", "VP26", "", 4),
        ("pinpoint", "VP26", "Appendix Q", 4), ("pinpoint", "VP26", "Table 3, p. 67", 4),
        ("plain-key", "VP26", "", 5), ("pinpoint", "VP26", "§C.5, p. 28", 5),
    ]
    assert all(r["urls"] == ["https://arxiv.org/pdf/2601.00001"] for r in rows)
    assert [(row["kind"], row["key"]) for row in inventory(manuscript, manuscript, settling=True)["occurrences"]] == [
        ("bibliography", "VP26")]


def test_numbered_bibliography_and_proof_labels_in_prose():
    manuscript = ("Proposition 3 gives the reduction. See [3] for the comparison.\n\n## References\n\n"
                  "3. M. Bačák, *Old and new challenges in Hadamard spaces*, inequality (1), p. 2.\n"
                  "10. G. Frobenius, *Über die Charaktere der symmetrischen Gruppe*, §4, equations (5)–(7), pp. 523–524.\n"
                  "13. A. Weston, *On locating isometric subspaces*, no. 3, doi:10.4153/CMB-2001-037-5.\n")
    rows = inventory(manuscript, manuscript, settling=True)["occurrences"]
    assert [(row["kind"], row["key"], row["line"]) for row in rows] == [
        ("key", "3", 1), ("bibliography", "3", 5), ("bibliography", "10", 6), ("bibliography", "13", 7)]
    assert rows[0]["column"] == manuscript.index("[3]") + 1


def test_draft_provenance_uses_the_frozen_route_evidence():
    from release_review import drafted_review_provenance

    source = ("## Context\n\n**Role in the whole proof.** The chain ends at the dichotomy. "
              "All recorded mathematical inputs are discharged. The route axiom check was not run.\n\n"
              "## References\n\nAn automated citation check compared each citation below against a "
              "fetched copy of the cited work.\n\n- [C1] Author. *Book*. Press, 2007.\n")
    assert drafted_review_provenance(source, {"status": "not_configured"}) == (
        "## Context\n\n**Role in the whole proof.** The chain ends at the dichotomy. "
        "No route was configured for tracing the discharge of inputs or checking route axioms.\n\n"
        "## References\n\n- [C1] Author. *Book*. Press, 2007.\n"
    )


def test_missing_edition_stays_open_and_is_reported_as_unchecked():
    reason = "missing or ambiguous source edition"
    row = dict(status="UNVERIFIABLE", key="C1", line=66, reason_type="metadata", checked=reason, reason=reason)
    assert settling.accept_class("v1/citation/a", reason, row) is None
    checked = dict(status="VERIFIED", key="C1", line=90, checked="Read the article and its appendix")
    assert settling.citation_note([row, checked], auto=True) == (
        "# Citation note\n\n- C1 — Not checked against a source copy (manuscript line 66).\n"
    )


def test_issues_groups_accepted_citations_without_losing_their_scope(tmp_path):
    rows = [dict(id=f"v1/citation/{key}", reference_key="C3", title="Old and new challenges in Hadamard spaces",
                 **{"class": kind}, first_version=1, item=reason, detail="")
            for key, kind, reason in [("a", "reference", "Cited source page unreachable"),
                                      ("b", "bibliography", "Metadata unconfirmed"),
                                      ("c", "reference", "Cited source page unreachable")]]
    report = settling.issues_md(tmp_path, {"version": 1, "accepted": rows})
    assert report.count("Old and new challenges in Hadamard spaces") == 1
    assert "| C3 | Old and new challenges in Hadamard spaces | 3 |" in report
    assert "2 places: source copy not checked" in report
    assert "1 place: bibliography metadata not confirmed" in report
    assert all(row["id"] not in report for row in rows)
