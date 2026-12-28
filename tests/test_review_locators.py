import pytest

from citation_inventory import CitationReview, inventory
from review_locators import check

URL = "https://example.org/paper.pdf"
BIB = f"\n\n## References\n- [VP26] Paper. {URL}\n"
TEXT = """=== PDF page 7 ===
Overview.
=== PDF page 28 ===
C.5. Standard facts
=== PDF page 30 ===
Theorem D.2 (two cases). Statement.
D.2. Proof of Theorem D.2. First assume contraction fails.
Proof. Begin here.
Step 1: subadditivity.
=== PDF page 31 ===
Step 2: completion.
=== PDF page 33 ===
Lemma E.4 (balanced products). Statement.
=== PDF page 58 ===
Theorem K.6 (accelerators). Statement.
=== PDF page 59 ===
Theorem K.7 (lower bound). Statement.
=== PDF page 61 ===
Appendix M. All fields
Proposition M.2 (sums). Statement.
Theorem M.3 (all fields). Statement.
=== PDF page 62 ===
Proof. Reduce the claim.
"""


@pytest.mark.parametrize("printed, quotes", [
    ("Lemma E.4, p. 33", ["Lemma E.4 (balanced products). Statement."]),
    ("Theorem K.7, pp. 58–59", ["Theorem K.7 (lower bound). Statement."]),
    ("§C.5, p. 28", ["C.5. Standard facts"]),
    ("Appendix M", ["Appendix M. All fields"]),
    ("proof of Theorem D.2, Step 1, p. 30", ["Step 1: subadditivity."]),
    ("p. 7 and Lemma E.4, p. 33", ["=== PDF page 7 ===", "Lemma E.4 (balanced products). Statement."]),
    ("Proposition M.2, p. 61, proof of Theorem M.3, pp. 61–62",
     ["Proposition M.2 (sums). Statement.", "Proof. Reduce the claim."]),
])
def test_pinned_locators_resolved_before_dispatch(tmp_path, printed, quotes):
    source = f"Proposition 3, Theorem 1, §2 and lines 1–5 use [VP26, {printed}]." + BIB
    review = CitationReview(tmp_path / "review/v1", {"settling_policy": 7, "citation_model_sha256": "test"},
                            source, source, {URL: ({}, TEXT)}, None, [], [], [])
    review.sources[URL] = dict(original="test", media="application/pdf")
    review.local[URL] = ({}, TEXT)
    results, _, _, pending = review.select()
    assert [results[r["id"]]["quote"] for r in review.rows if r["id"] in results] == quotes
    assert [r["kind"] for r in pending if r["line"] == 1] == ["key"]


def test_step_is_scoped_to_its_proof_and_page():
    assert check("proof of Theorem D.2, Step 2, p. 30", TEXT) == (
        "", "proof of Theorem D.2, Step 2, p. 30 does not match. Found Step 2 on p. 31.")
    other = TEXT + "\nTheorem M.4 (another theorem).\nProof.\nStep 3: unrelated."
    quote, error = check("proof of Theorem D.2, Step 3", other)
    assert (quote, error) == ("", "Step 3 absent under Theorem D.2")


def test_explicit_attribution_and_local_heading():
    source = "**Proposition 3 (mean defect).** [VP26]. Lemma E.4 of [VP26] proves this." + BIB
    rows = inventory(source, source, settling=True)["occurrences"]
    assert [(r["key"], r["locator"]) for r in rows if r["line"] == 1] == [
        ("VP26", ""), ("VP26", "Lemma E.4"), ("VP26", "")]


def test_unpinned_preprint_preserves_edition_and_locator():
    paper = ("See [Stu03, Bonn preprint, Proposition 2.4, p. 6].\n\n## References\n"
             "- [Stu03] [Chapter](https://example.org/chapter) [Bonn preprint](https://example.org/preprint)")
    rows = inventory(paper, paper, settling=True)["occurrences"]
    assert [(r["kind"], r["locator"], r["urls"], r["hold"]) for r in rows if r["line"] == 1] == [
        ("key", "", ["https://example.org/preprint"], ""),
        ("pinpoint", "Proposition 2.4, p. 6", ["https://example.org/preprint"], ""),
    ]


def test_archive_reopens_local_locator_without_semantic_support(tmp_path):
    from citation_inventory import verify_objects
    from review_history import sha
    from review_paper import PDF, TEXT as PAPER_TEXT, URL as PAPER_URL

    folder = tmp_path / "release-review/v1"
    evidence = folder / "inputs/evidence"
    evidence.mkdir(parents=True)
    packet = tmp_path / "packet"
    packet.mkdir()
    url = "https://github.com/example/paper/blob/" + "1" * 40 + "/paper.pdf"
    source = ("Proposition 3 uses [VP26, Lemma E.4, p. 33]. "
              "Compare [VP26, Theorem K.7, p. 58]." + BIB.replace(URL, url))
    files = {PDF: b"pinned PDF", PAPER_TEXT: TEXT.encode(), PAPER_URL: url.encode()}
    for name, data in files.items():
        (folder / "inputs" / name).write_bytes(data)
    state = dict(settling_policy=7, review_policy=7, version=1, citation_model_sha256="checker",
                 hashes={name: sha(data) for name, data in files.items()}, manuscript_sha256=sha(source.encode()))
    state["review_workflow"] = {"accept_limitations": 1}
    pinned = {url: (dict(pdf_sha256=sha(files[PDF]), sha256=sha(files[PAPER_TEXT]), url=url), TEXT)}
    review = CitationReview(folder, state, source, source, pinned, None, [], [], [])
    review.stage(packet)
    checked = []

    def checker(rows, retry):
        checked.extend(r["kind"] for r in rows)
        for suffix in ("json", "raw"):
            (folder / f"verify-citations/reply-1.{suffix}").write_text("[]")
        assert "include the required problem field" in review.instruction(rows, retry)
        return [dict(id=r["id"], status="UNVERIFIABLE", checked="No claim check", quote="",
                     problem="wrong-binding" if r["kind"] == "key" else ["missing-evidence"]) for r in rows], 1, ""

    rows, _, index = review.verify(checker)
    ledger = dict(citations=rows, occurrences=index, inventory_sha256=review.inventory_digest,
                  editions_sha256=review.editions_digest, manuscript_sha256=state["manuscript_sha256"])
    verify_objects(folder, state, ledger)
    assert set(checked) == {"bibliography", "key"}
    assert {row.get("problem") for row in rows if row["checked"] == "No claim check"} == {None, "wrong-binding"}
    assert [(r["locator"], r["status"], r["checked"]) for r in rows if r["locator"].startswith(("Lemma", "Theorem"))] == [
        ("Lemma E.4, p. 33", "VERIFIED", "Located Lemma E.4, p. 33 in the frozen paper"),
        ("Theorem K.7, p. 58", "UNVERIFIABLE", "Theorem K.7, p. 58 does not match. Found Theorem K.7 on p. 59."),
    ]
    assert [(r["locator"], r["reason_type"]) for r in rows if "reason_type" in r] == [
        ("Theorem K.7, p. 58", "mismatch"),
    ]


def test_appendix_subsection_is_bound_to_its_own_page():
    from review_locators import check

    source = ("=== PDF page 1 ===\nAppendix Q. The development\nQ.2. Declarations\n"
              "=== PDF page 2 ===\nQ.3. Differences between the text and the development\n")
    assert check("Appendix Q.3, p. 2", source) == ("Q.3. Differences between the text and the development", "")
    assert check("Appendix Q.3, p. 1", source) == ("", "Appendix Q.3, p. 1 does not match. Found Q.3 on p. 2.")


def test_conflicting_link_holds_locator_as_well_as_claim():
    paper = "See [VP26, Lemma E.4, p. 33](https://example.org/other.pdf)." + BIB
    rows = inventory(paper, paper, settling=True)["occurrences"]
    assert [(r["kind"], r["hold"]) for r in rows if r["line"] == 1 and r["key"] == "VP26"] == [
        ("key", "caption and bibliography editions differ"),
        ("pinpoint", "caption and bibliography editions differ"),
    ]


def test_next_appendix_at_top_of_page_does_not_extend_previous_one():
    text = "=== PDF page 1 ===\nAppendix M. Results\nText.\n=== PDF page 2 ===\nAppendix N. Proofs\n"
    assert check("Appendix M, p. 2", text) == ("", "Appendix M, p. 2 does not match. Found Appendix M on p. 1.")


def test_explicit_numbered_ranges_keep_their_owner():
    paper = "Theorems 2–4 of\n[VP26] and [VP26, Lemmas 5–7]." + BIB
    rows = inventory(paper, paper, settling=True)["occurrences"]
    assert [r["locator"] for r in rows if r["kind"] == "pinpoint"] == [
        "theorem 2", "theorem 3", "theorem 4", "lemma 5", "lemma 6", "lemma 7"]


def test_missing_page_and_incidental_mention_have_distinct_diagnostics():
    text = TEXT + "\nSee Lemma E.5 for a generalization."
    assert check("Lemma E.4, p. 34", text) == ("", "Page 34 absent from frozen text")
    assert check("Lemma E.5, p. 33", text) == ("", "Lemma E.5 heading absent from frozen text")
