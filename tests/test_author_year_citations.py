from citation_inventory import inventory


def citations(text):
    return inventory(text, text, settling=True)["occurrences"]


def test_author_year_and_narrative_own_their_locators():
    url = "https://example.org/Ptensor.pdf"
    text = (
        f"The rule is in [Raz, 2013, §2]({url}). [k] and [0, 1] are notation.\n\n"
        "Raz (2013) shows the rule.\n\n"
        "## References\n\n"
        "- Ran Raz. *Tensor-Rank and Lower Bounds for Arithmetic Formulas*. Journal of the ACM 60, 2013.\n"
    )
    rows = citations(text)
    assert [(r["line"], r["locator"], r["urls"], r["hold"]) for r in rows] == [
        (1, "", [url], ""), (1, "§2", [url], ""), (3, "", [url], ""), (7, "", [url], ""),
    ]


def test_conference_year_and_journal_year_distinguish_editions():
    url = "https://eccc.weizmann.ac.il/report/2003/067/download/"
    doi = "https://doi.org/10.1145/1568318.1568320"
    text = (
        f"See [Raz, ECCC 2003, §1.1; JACM 2009]({url}).\n\n"
        "## References\n\n"
        f"- Ran Raz. *Multi-linear formulas for permanent and determinant*. Journal of the ACM 56, 2009. {doi}\n"
    )
    rows = citations(text)
    assert [(r["locator"], r["urls"], r["hold"]) for r in rows if r["line"] == 1] == [
        ("", [url], ""), ("§1.1", [url], ""), ("", [doi], ""),
    ]


def test_venue_year_and_edition_mismatch():
    text = (
        "See [Brand, Kaski and Wang, ESA 2026, equation (1)]"
        "(https://doi.org/10.4230/LIPIcs.ESA.2026.63).\n\n"
        "See [Limaye, Srinivasan and Tavenas, FOCS 2021](https://example.org/preprint).\n\n"
        "## References\n\n"
        "- Cornelius Brand, Petteri Kaski and Jiaheng Wang. *Partition Rank and Algebraic Circuit Lower Bounds*. "
        "European Symposium on Algorithms (ESA), 2026. https://drops.dagstuhl.de/entities/document/10.4230/LIPIcs.ESA.2026.63\n"
        "- Nutan Limaye, Srikanth Srinivasan and Sébastien Tavenas. *Superpolynomial Lower Bounds*. "
        "2021 IEEE Annual Symposium on Foundations of Computer Science (FOCS), 2022. https://example.org/published\n"
    )
    rows = citations(text)
    assert [(r["line"], r["locator"], r["hold"]) for r in rows if r["kind"].startswith("author")] == [
        (1, "", ""), (1, "equation (1)", ""),
        (3, "", "Link for Limaye, Srinivasan and Tavenas, FOCS 2021 differs from the edition identified in References"),
    ]


def test_archived_arxiv_receipt_supplies_the_same_edition_to_narrative():
    text = (
        "Botero et al. (2026, Lemma 4.13) give the formula.\n\n"
        "## References\n\n"
        "- Alonso Botero, Matthias Christandl, Thomas C. Fraser, Itai Leigh and Harold Nieuwboer. "
        "*On quantum functionals for higher-order tensors*. arXiv, report 2604.18283v2, 2026.\n"
    )
    rows = inventory(text, text, settling=True, archived_urls=[
        "https://arxiv.org/pdf/2604.18283v1", "https://arxiv.org/html/2604.18283v2",
    ])["occurrences"]
    assert [(r["locator"], r["urls"], r["hold"]) for r in rows] == [
        ("", ["https://arxiv.org/html/2604.18283v2"], ""),
        ("Lemma 4.13", ["https://arxiv.org/html/2604.18283v2"], ""),
        ("", ["https://arxiv.org/html/2604.18283v2"], ""),
    ]


def test_bracket_key_edition_alternatives_keep_their_pinpoint():
    text = (
        "See [VP26, preprint, p. 5].\n\n"
        "## References\n\n"
        "- [VP26] [preprint](https://example.org/preprint) and [journal](https://example.org/journal).\n"
    )
    rows = citations(text)
    assert [(r["kind"], r["locator"], r["urls"]) for r in rows if r["line"] == 1] == [
        ("key", "", ["https://example.org/preprint"]),
        ("pinpoint", "p. 5", ["https://example.org/preprint"]),
    ]


def test_available_preprint_does_not_resolve_an_unlinked_journal_edition():
    text = (
        "See [Raz, ECCC 2003, §1.1; JACM 2009](https://eccc.weizmann.ac.il/report/2003/067/download/).\n\n"
        "## References\n\n"
        "- Ran Raz. *Multi-linear formulas for permanent and determinant*. Journal of the ACM 56, 2009.\n"
    )
    rows = citations(text)
    assert [(row["key"], row["urls"], row["hold"]) for row in rows if row["kind"] == "author-year"] == [
        ("Raz, ECCC 2003", ["https://eccc.weizmann.ac.il/report/2003/067/download/"], ""),
        ("Raz, JACM 2009", [], "No source URL or DOI for Raz, JACM 2009; identify the cited edition and supply its source"),
    ]
