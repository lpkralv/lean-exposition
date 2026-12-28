"""Offline layout checks on manuscript fixtures and on review boundaries."""

from collections import Counter
from pathlib import Path

import pytest

from layout_stage import evidence_directory, verify_layout
from manuscript_layout import check, growth, limits, round_limits
from review_layout import open_layout, waivers
from review_settling import preflight
from run_pipeline import PipelineError, exposition_warnings
from statement_invariance import Difference, compare
from test_review_settling import finding, put, round_data


FIXTURES = Path(__file__).parent / "fixtures"
MARKDOWN = """**Theorem 1.** For $x ∈ ℝ$, $x ≤ 2$ [Doe20, p. 3].
"""
LATEX = r"""
\begin{document}
\begin{theorem}
For \(x\in\!\mathbb{R}\), \[x\leq 2\] \cite[p.~3]{Doe20}.
\end{theorem}
\end{document}
"""




def test_inline_math_limits_and_relations():
    text = r"""Set \(a \le b \le c\), $d+e+f+g+h$, and $d=e$.

$$a\le b\le c$$

`$a=b=c$`
"""
    assert [(f.line, f.passage) for f in check(text, {"inline_math_chars": 8})] == [
        (1, r"\(a \le b \le c\)"), (1, "$d+e+f+g+h$")]
    assert [f.passage for f in check(text, {"inline_math_chars": 100, "inline_relations": 3})] == []


def test_paragraph_exemptions_and_limit_from_toml():
    import tomllib

    sentence = "One two three four five six seven."
    text = f"""# Paper

{sentence}

| Column |
| --- |
| {sentence} |

Left | Right
:--- | ---:
Left | {sentence}

## References and companion papers

{sentence}

## Concordance

{sentence}

## Notes

Six words are permitted in prose.
"""
    table = tomllib.loads("[layout]\nparagraph_words = 6\nsections_per_example = 0\n")["layout"]
    result, = check(text, limits(table))
    assert (result.check, result.line, result.passage) == ("paragraph", 3, sentence)


def test_section_without_subheading():
    text = """# Exposition

## Long section

A few words.

Many more words.

## Section with a subsection

A few words. Many more words.

### Subsection

Short paragraph.
"""
    row, = check(text, {"section_words": 5})
    assert (row.check, row.line, row.message) == (
        "section", 3, "section 'Long section' has 6 words without a subsection (limit 5)")


def test_disclosures_in_abstract_and_proof_with_notes_exempt():
    text = """## Abstract

The result follows. The DOI resolution was blocked.

## Proof

The checker read the Russian original. Apply the result.
□

The pipeline checked the proof.

## Sources and checking

No human checked the proof.
"""
    assert [(row.check, row.passage) for row in check(text)] == [
        ("disclosure", "The DOI resolution was blocked."),
        ("disclosure", "The checker read the Russian original."),
        ("disclosure", "The pipeline checked the proof."),
    ]


def test_tex_proof_and_footnote():
    text = r"""\begin{document}
\begin{proof}
The result follows.\footnote{The citation ledger reports the source was unavailable.}
\subsection*{The other case}
Lean checked the declaration.
\end{proof}
The source behind a paywall is described in the notes.
\end{document}
"""
    assert [(row.check, row.line, row.passage) for row in check(text)] == [
        ("disclosure", 5, "Lean checked the declaration."), ("formal-language", 5, "Lean")]


def test_formal_language_in_body_and_checking_section():
    text = "Apply `Nat.add_comm` to the sum.\n\n## Sources and checking\n\nSee `Nat.add_assoc`.\n"
    row, notes = check(text)
    assert (row.check, row.line) == ("formal-language", 1)
    assert (notes.check, notes.line, notes.passage) == ("formal-language", 5, "Nat.add_assoc")
    assert "`Nat.add_comm`" in row.message
    assert "Say the thing in mathematics and leave the source name to the concordance." in row.message


def test_formal_language_scans_abstract_proof_and_concordance():
    text = r"""**Abstract.** Lean 4 and Lean give the result. We lean on Leaner notation.

**Proof.** Use `add_comm` and `add_comm`. Ignore $`in_math`+\text{Lean}$.

\[
\text{Lean}+\texttt{also\_math}
\]

[^note]: Lean and `in_note`.

    Lean also appears in the second paragraph of the note.

## Appendix: concordance

| Claim | Source location |
| --- | --- |
| Bound | `Proof.bound` |

## References

- *Lean and `ref_title`*
"""
    assert [(row.line, row.passage) for row in check(text)] == [
        (1, "Lean 4"), (1, "Lean"), (3, "add_comm"), (3, "add_comm"), (17, "Proof.bound")]


def test_formal_language_in_latex():
    text = r"""\begin{document}
\begin{proof}
Use \texttt{sum\_bound} and \lean{Proof.bound} in Lean.
Compare \(\texttt{not\_prose}+\text{Lean}\).\footnote{Lean and \texttt{note\_name}.}
\end{proof}
\section*{Build and revision record}
Lean and \texttt{build\_name}.
\end{document}
"""
    assert [(row.line, row.passage) for row in check(text)] == [
        (3, "sum_bound"), (3, "Proof.bound"), (3, "Lean")]


def test_formal_language_in_wrapped_code_and_printed_link_labels():
    text = "Use ``\nNat.add_comm\n`` with [Lean 4](./Lean/Proof) and [the source](./Lean/Other).\n"
    assert [(row.line, row.passage) for row in check(text)] == [(2, "Nat.add_comm"), (3, "Lean 4")]


def test_formal_language_matches_whole_words_in_emphasized_prose():
    text = "__Lean__ and _Lean 4 in prose_. Leaner and Lean_suffix also appear.\n"
    assert [(row.line, row.passage) for row in check(text)] == [(1, "Lean"), (1, "Lean 4")]


def test_formal_language_preflight_and_layout_require_repair_or_waiver(tmp_path):
    text = "Apply `Nat.add_comm` to the sum.\n"
    fixed = "Commute the summands.\n"
    config = limits({"sections_per_example": 0})
    first = round_data(tmp_path, 1, text)
    put(first / "round.json", dict(version=1, layout_limits=config))
    row, = open_layout(first, dict(layout_limits=config))
    assert row["category"] == "layout"
    with pytest.raises(PipelineError, match=r"Line 1:.*Nat.add_comm"):
        preflight(first, text, layout_limits=config)
    with pytest.raises(PipelineError, match=r"Manuscript layout checks failed:.*\n.*Nat.add_comm"):
        verify_layout(text, fixed, config)
    preflight(first, fixed, layout_limits=config)
    put(first / "disposition.json", dict(owner_rulings=[dict(id=row["id"], decision="reject")]))
    preflight(first, text, layout_limits=config)
    verify_layout(text, text, config, waived=waivers(first, include_current=True))
    with pytest.raises(PipelineError, match="Candidate layout checks failed"):
        verify_layout(text, text + text, config, waived=waivers(first, include_current=True))
    with pytest.raises(PipelineError, match=r"Line 1:.*Nat.add_comm"):
        preflight(first, "Now use `Nat.add_comm`.", layout_limits=config)




def test_legacy_layout_limits_keep_policy_and_evidence_path(tmp_path):
    text = "Use Lean and `Nat.add_comm`.\n"
    old = dict(abstract_words=250, paragraph_words=200, inline_math_chars=60, inline_relations=2,
               section_words=1500, abstract_added_sentences=2)
    state = dict(version=1, layout_limits=old)
    first = round_data(tmp_path, 1, text)
    put(first / "round.json", state)
    configured = limits({"sections_per_example": 0})
    assert len(list(check(text, configured))) == 2
    assert not list(check(text, limits({"reject_formal_language": False, "sections_per_example": 0})))
    selected = round_limits(configured, state)
    assert selected == old
    assert not open_layout(first, state)
    preflight(first, text, layout_limits=selected)
    verify_layout(text, text, selected)
    assert evidence_directory(tmp_path, state, {"manuscript_sha256": "draft"}).name == "layout-draft-eeb42e7c7fd1"
    assert round_limits(limits({"reject_formal_language": False, "sections_per_example": 0}), dict(layout_limits=configured)) == configured


def test_growth_guard_names_line_anchored_abstract_repair(tmp_path):
    text = "# Paper\n" + "\n" * 10 + (
        "**Abstract.** The result holds for all fields. " + "word " * 241 + "\n")
    repair = finding(1, "journal", 12, "The result holds", "Line 12: add the missing condition.")
    path = round_data(tmp_path, 1, text, [repair])
    candidate = text.replace("for all fields", "for all fields under the stated additional mathematical condition " + "word " * 28)
    with pytest.raises(PipelineError, match=r"v1/journal/F1 \(Line 12: add .*abstract.*Sources and checking"):
        preflight(path, candidate, layout_limits=limits({"sections_per_example": 0}))


def test_growth_guard_paragraph_sentence_and_disclosure():
    old = "**Abstract.** The result holds.\n\n## Main\n\n**Proof.** Start with zero.\n"
    new = old.replace("The result holds.", "The result holds. One. Two. Three.")
    new = new.replace("Start with zero.", "Start with zero. The citation ledger reports the source was unavailable.")
    assert [(row.check, row.line) for row in growth(old, new, {"paragraph_words": 9})] == [
        ("paragraph-growth", 5), ("abstract-sentences", 1), ("disclosure-growth", 5)]
    moved = old + "\n## Sources and checking\n\nThe citation ledger reports the source was unavailable.\n"
    assert list(growth(old, moved)) == []


def test_growth_guard_exempts_the_regenerated_citation_note():
    old = "**Abstract.** The result holds.\n\n## Main\n\nStart with zero.\n"
    note = old + "\n## Citation note\n\n" + "".join(
        f"- Source {n} — the cited page was unreachable.\n" for n in range(1, 11))
    assert list(growth(old, note, {"paragraph_words": 9})) == []
    body = old.replace("Start with zero.", "Start with zero. " + "word " * 10)
    assert [row.check for row in growth(old, body, {"paragraph_words": 9})] == ["paragraph-growth"]


def test_numbered_layout_obligations_are_waivable_and_follow_check(tmp_path):
    state = dict(layout_limits=limits({"sections_per_example": 0}))
    text = "**Proof.** The citation ledger reports the source was unavailable.\n"
    first = round_data(tmp_path, 1, text)
    row, = open_layout(first, state)
    assert row["category"] == "layout"
    assert row["blocker"].endswith("Line 1: move to notes — checking disclosure or provenance")
    second = round_data(tmp_path, 2, text)
    assert open_layout(second, state) == [row]
    put(first / "disposition.json", dict(owner_rulings=[dict(id=row["id"], decision="reject")]))
    assert open_layout(second, state) == []
    fixed = round_data(tmp_path, 3, text.replace("**Proof.**", "## Sources and checking\n\n"))
    assert open_layout(fixed, state) == []


def test_md_tex_constant_change_blocks_layout():
    verify_layout(MARKDOWN, LATEX, limits({"sections_per_example": 0}))
    changed = LATEX.replace(r"\leq 2", r"\leq 3")
    assert list(compare(MARKDOWN, changed)) == [
        Difference("statement theorem 1", "changed", r"For <math x \in \mathbb R>, <math x \le 2> .",
                   r"For <math x \in \mathbb R>, <math x \le 3> ."),
        Difference("formula", "changed", r"x \le 2", r"x \le 3"),
    ]
    with pytest.raises(PipelineError, match=r"formula changed:.*2.*3"):
        verify_layout(MARKDOWN, changed, limits({"sections_per_example": 0}))


def test_invariance_accepts_consolidated_formula_and_checks_pinpoints():
    source = MARKDOWN + "\n**Proof.** Apply $x ≤ 2$ again.\n"
    changed = LATEX.replace("p.~3", "p.~4")
    assert list(compare(source, changed)) == [
        Difference("citation pinpoint Doe20", "changed", "p.3", "p.4"),
    ]
    assert list(compare("", MARKDOWN)) == [
        Difference("statement theorem 1", "appeared", after=r"For <math x \in \mathbb R>, <math x \le 2> ."),
        Difference("formula", "appeared", after=r"x \in \mathbb R"),
        Difference("formula", "appeared", after=r"x \le 2"),
        Difference("citation pinpoint Doe20", "appeared", after="p.3"),
    ]


def test_policy7_layout_lifecycle_and_offline_stage(tmp_path, monkeypatch):
    import json
    import sqlite3

    from test_release_review import CHECKING_NOTE, CITATION_NOTICE, paper_conventions, plan_review_run

    cli, run = plan_review_run(tmp_path, monkeypatch, mixed_external=True, legacy=False,
                               plan_options=("--call-cap", "100"))
    target = run / "target.toml"
    target.write_text(target.read_text() + "\n[layout]\ninline_math_chars = 4\nparagraph_words = 45\nsections_per_example = 0\n")
    draft = tmp_path / "draft.md"
    argument = "The same rule holds for each finite sum."
    draft.write_text(paper_conventions("# Paper\n\n**Theorem 1.** The identity $x=x+0$ holds.\n\n"
                     "**Proof.** Apply the additive identity. " + " ".join([argument] * 6)
                     + "\n\n∎\n\n## About this document\n\nSeminar notes.\n"))
    history = run / "release-review"
    cli("review", run.name, "--manuscript", draft, NO_FINDINGS="1")
    first = json.loads((history / "current.json").read_bytes())
    row, = first["obligations"]
    assert first["status"] == "held" and row["category"] == "layout"
    assert "paragraph" in row["blocker"]
    assert "display this" in (run / "CLEANUP.md").read_text()
    assert first["blockers"] == [row["blocker"]]
    assert json.loads((history / "v1/round.json").read_bytes())["layout_limits"]["inline_math_chars"] == 4

    draft.write_text(draft.read_text().replace("Seminar notes.", "Revised seminar notes."))
    cli("review", run.name, "--revision", draft, NO_FINDINGS="1")
    assert "- " + row["blocker"] in (history / "v2/DELTA.md").read_text()
    decision = tmp_path / "ruling.json"
    cli("owner-ruling-form", run.name, "--form", decision, "--owner", "Seminar editor",
        "--id", row["id"], "--decision", "reject", "--reason", "Keep this explanation in one paragraph.")
    cli("review", run.name, "--owner-ruling", decision, NO_FINDINGS="1")
    assert json.loads((history / "current.json").read_bytes())["status"] == "ready for owner"
    cli("review", run.name, "--final-read", NO_FINDINGS="1")
    final = json.loads((history / "current.json").read_bytes())
    assert (final["version"], final["status"], final["blockers"]) == (3, "ready for owner", [])

    latex = tmp_path / "candidate.tex"
    typeset = (r"\begin{document}\begin{theorem}The identity \[x=x+0\] holds.\end{theorem}" "\n\n"
               r"\begin{proof}Apply the additive identity. " + " ".join([argument] * 3) + "\n\n"
               + " ".join([argument] * 3) + "\n" r"\end{proof}" "\n\n"
               r"\section*{About this document}" "\nRevised seminar notes.\n\n"
               + r"\section{Notation}" + "\n" + CITATION_NOTICE + "\n\n"
               + r"\section{Sources and checking}" + "\n" + CHECKING_NOTE + "\n" r"\end{document}")
    latex.write_text(typeset)
    with sqlite3.connect(run / "attempts.sqlite") as db:
        prior = db.execute("SELECT count(*) FROM starts").fetchone()[0]
        output_alias = tmp_path / "output-alias"
        output_alias.symlink_to(tmp_path, target_is_directory=True)
        out = output_alias / "layout"
        cli("layout", run.name, "--manuscript", draft, "--out", out, "--check", latex)
        assert "Revised seminar notes." in (out / "LAYOUT-BRIEF.md").read_text()
        latex.write_text(latex.read_text().replace("x+0", "x+1"))
        bad = cli("layout", run.name, "--manuscript", draft, "--out", out, "--check", latex, check=False)
        assert bad.returncode == 1 and "formula changed" in bad.stderr
        cap = cli("layout", run.name, "--manuscript", draft, "--out", out, "--write",
                  "--call-cap", "0", check=False)
        assert cap.returncode and "exceeds call cap 0" in cap.stderr
        assert db.execute("SELECT count(*) FROM starts").fetchone()[0] == prior
    for name in ("claude", "codex"):
        provider = tmp_path / "bin" / name
        provider.write_text(provider.read_text().replace(
            'if task.startswith("Reformat only"):',
            'if task.startswith("# Layout pass"):\n    reply(os.environ["LAYOUT_REPLY"])\n\n'
            'if task.startswith("Reformat only"):'))
    tex = (r"\documentclass{article}\usepackage{amsthm}\newtheorem{theorem}{Theorem}"
           "\n\n" + typeset)
    cli("layout", run.name, "--manuscript", draft, "--out", out, "--write",
        "--call-cap", "100", LAYOUT_REPLY=tex)
    assert (out / "paper.tex").read_text() == tex + "\n"
    assert (out / "paper.pdf").read_bytes().startswith(b"%PDF-")
    with sqlite3.connect(run / "attempts.sqlite") as db:
        assert db.execute("SELECT job FROM starts WHERE id > ?", (prior,)).fetchall() == [("release-layout",)]


def test_formal_language_holds_first_review_and_release_export(tmp_path, monkeypatch):
    import sqlite3

    from test_release_review import approve_in_terminal, paper_conventions, plan_review_run

    cli, run = plan_review_run(tmp_path, monkeypatch, mixed_external=True, legacy=False,
                               sections_per_example=0, plan_options=("--call-cap", "100"))
    draft = tmp_path / "draft.md"
    draft.write_text(paper_conventions("# Paper\n\nApply `Nat.add_comm` to the sum.\n\n"
                     "## About this document\n\nSeminar notes.\n"))
    history = run / "release-review"
    for args in (("--preflight",), ()):
        rejected = cli("review", run.name, "--manuscript", draft, *args, check=False)
        assert rejected.returncode == 1 and "Line 3: `Nat.add_comm`" in rejected.stderr
        assert not (history / "v1").exists()
    with sqlite3.connect(run / "attempts.sqlite") as db:
        assert db.execute("SELECT count(*) FROM starts").fetchone() == (0,)

    draft.write_text(draft.read_text().replace("Apply `Nat.add_comm` to the sum.", "Commute the summands."))
    cli("review", run.name, "--manuscript", draft, NO_FINDINGS="1")
    approve_in_terminal(run, history / "v1")
    bundle = tmp_path / "bundle"
    cli("export", run.name, "--dest", bundle, "--purpose", "release")
    assert (bundle / "exposition.md").read_bytes() == draft.read_bytes()


def test_default_layout_blocks_release_until_invariance_passes(tmp_path, monkeypatch):
    import json
    import sqlite3

    from test_release_review import CHECKING_NOTE, CITATION_NOTICE, approve_in_terminal, paper_conventions, plan_review_run

    cli, run = plan_review_run(tmp_path, monkeypatch, mixed_external=True, legacy=False,
                               layout=True, plan_options=("--call-cap", "100"))
    with (run / "target.toml").open("a") as target:
        target.write("\n[layout]\nsections_per_example = 0\n")
    draft = tmp_path / "draft.md"
    draft.write_text(paper_conventions("# Paper\n\n**Theorem 1.** The identity $x=x+0$ holds.\n\n"
                     "**Proof.** Apply the additive identity.\n\n∎\n\n## About this document\n\nSeminar notes.\n"))
    tex = (r"\documentclass{article}\usepackage{amsmath,amsthm}\newtheorem{theorem}{Theorem}"
           "\n" r"\begin{document}\begin{theorem}The identity \[x=x+0\] holds."
           r"\end{theorem}\begin{proof}Apply the additive identity.\end{proof}"
           r"\section*{About this document}Seminar notes." "\n"
           + r"\section{Notation}" + "\n" + CITATION_NOTICE + "\n\n"
           + r"\section{Sources and checking}" + "\n" + CHECKING_NOTE + "\n" r"\end{document}")
    candidate = tmp_path / "candidate.tex"
    candidate.write_text(tex.replace("x+0", "x+1"))
    rejected = cli("review", run.name, "--manuscript", draft, "--layout", candidate,
                   NO_FINDINGS="1", check=False)
    assert rejected.returncode and "formula changed" in rejected.stderr
    root = run / "release-review"
    current = json.loads((root / "current.json").read_bytes())
    assert current["status"] == "held"
    assert current["layout"] == {"status": "pending"}
    release = cli("export", run.name, "--dest", tmp_path / "bundle", "--purpose", "release", check=False)
    assert release.returncode and "Release layout pending" in release.stderr

    for name in ("claude", "codex"):
        provider = tmp_path / "bin" / name
        provider.write_text(provider.read_text().replace(
            'if task.startswith("Reformat only"):',
            'if task.startswith("# Layout pass"):\n    reply(os.environ["LAYOUT_REPLY"])\n\n'
            'if task.startswith("Reformat only"):'))
    cli("review", run.name, LAYOUT_REPLY=tex)
    current = json.loads((root / "current.json").read_bytes())
    assert current["status"] == "ready for owner"
    assert current["layout"]["statement_invariance"] == "passed"
    assert (root / next(name for name in current["layout"]["artifacts"] if name.endswith("paper.pdf"))
            ).read_bytes().startswith(b"%PDF-")
    with sqlite3.connect(run / "attempts.sqlite") as db:
        assert db.execute("SELECT count(*) FROM starts WHERE job = 'release-layout'").fetchone() == (1,)
    cli("review", run.name, "--final-read", NO_FINDINGS="1")
    final = json.loads((root / "current.json").read_bytes())
    assert final["layout"] == current["layout"]
    approve_in_terminal(run, root / "v2")
    bundle = tmp_path / "bundle"
    cli("export", run.name, "--dest", bundle, "--purpose", "release")
    assert (bundle / "layout/paper.tex").read_text() == tex + "\n"
    assert (bundle / "layout/paper.pdf").read_bytes().startswith(b"%PDF-")
    assert json.loads((bundle / "BUILD-RECORD.json").read_bytes())["layout"] == final["layout"]


@pytest.mark.parametrize("environment", ["equation", "align", "gather", "multline"])
@pytest.mark.parametrize("star", ["", "*"])
def test_statement_boundaries_displays_and_macros(environment, star):
    source = ("> **Theorem 1 (Bound).** For positive $x$, $x ≤ 2$ [Doe20, p. 3].\n\n"
              "The exposition continues outside the statement.\n\n"
              "See [proof](https://example.org/Paper.lean#L10-L12).\n")
    env = environment + star
    tex = (r"\newcommand{\rooturl}{https://example.org/}"
           r"\def\inequality#1{#1\leq 2}"
           r"\newcommand{\bound}{\inequality}"
           r"\newcommand{\link}[2]{\href{\rooturl Paper.lean\#L#1}{#2}}"
           r"\begin{document}\begin{theorem}[A title; {\cite[p.~3]{Doe20}}]\label{bound}"
           rf"For positive \(x\), \begin{{{env}}}\tag{{A}}\bound{{x}}.\end{{{env}}}"
           r"\end{theorem}\link{10-L12}{proof}\end{document}")
    assert list(compare(source, tex)) == []
    for old, new in [(r"\leq 2", "<2"), ("positive ", ""), ("p.~3", "p.~4"),
                     ("10-L12", "10-L13")]:
        with pytest.raises(PipelineError, match="Layout changed protected content"):
            verify_layout(source, tex.replace(old, new), limits())


def test_statement_moves_report_destinations_and_keep_math_protected(capsys):
    source = ("**Proposition 1.** A pair is two objects. Suppose both objects are distinct. "
              "Then $r_1=2$. The author uses $r$ for rank.\n")
    tex = r"""\DeclareMathOperator{\rr}{rank}
\begin{document}
\begin{definition}[Pair]
A pair is two objects.
\end{definition}
\begin{proposition}
Suppose both objects are distinct. Then \(r_{1}=2\).
\footnote{The author uses \(r\) for rank.}
\end{proposition}
\end{document}"""
    verify_layout(source, tex, limits({"sections_per_example": 0}))
    warnings = capsys.readouterr().err
    assert "moved out of statement" in warnings
    assert "definition 1 at line 3" in warnings
    assert "footnote at line 8" in warnings
    for candidate in (tex.replace("r_{1}=2", "r_{1}=3"), tex.replace("uses \\(r\\)", "uses \\(s\\)"),
                      tex.replace("Suppose both objects are distinct. ", "")):
        with pytest.raises(PipelineError, match="Layout changed protected content"):
            verify_layout(source, candidate, limits({"sections_per_example": 0}))



def test_operator_and_multiple_aligned_rows():
    source = r"$\operatorname{rank}(A)=1$. $\operatorname{rank}(B)=2$."
    tex = r"""\DeclareMathOperator*{\rk}{rank}
\begin{document}
\begin{align*}
\rk(A)&=1. \\
\rk(B)&=2.
\end{align*}
\end{document}"""
    assert list(compare(source, tex)) == []
    assert list(compare(source, tex.replace("=1", "=3"))) == [
        Difference("formula", "changed", r"\operatorname { r a n k } ( A ) = 1",
                   r"\operatorname { r a n k } ( A ) = 3")
    ]


def test_pinpoint_in_printed_link_label_is_protected():
    source = "[Preprint, Proposition 2.4, p. 6](https://example.org/paper.pdf)"
    tex = (r"\newcommand{\preprint}[1]{\href{https://example.org/paper.pdf}{Preprint, #1}}"
           r"\begin{document}\preprint{Proposition~2.4, p.~6}\end{document}")
    assert list(compare(source, tex)) == []
    assert list(compare(source, tex.replace("p.~6", "p.~7"))) == [
        Difference("citation pinpoint https://example.org/paper.pdf", "changed",
                   "Proposition2.4,p.6", "Proposition2.4,p.7")
    ]
def test_latex_layout_counts_list_items_and_ignores_preamble_and_footnote():
    from manuscript_layout import check

    text = (r"\documentclass{article}" "\n"
            r"\newcommand{\fixture}{These preamble words are longer than a single prose paragraph.}" "\n"
            r"\begin{document}\begin{enumerate}" "\n"
            r"\item Three prose words.\footnote{Here are eight additional words inside the note.}" "\n"
            r"\item Four visible words here." "\n"
            r"\item This prose item has seven visible words." "\n"
            r"\end{enumerate}\end{document}" "\n")
    assert [(row.check, row.line, row.message) for row in check(text, {"paragraph_words": 4})] == [
        ("paragraph", 6, "paragraph has 7 words (limit 4)")]


def test_invariance_keeps_printed_pinpoint_in_converted_footnote():
    from statement_invariance import Difference, compare

    markdown = "The assertion uses a pinned locator.[^source]\n\n[^source]: See [VP26, Appendix Q.3, p. 66].\n"
    latex = (r"\begin{document}The assertion uses a pinned locator."
             r"\footnote{See {[}VP26, Appendix Q.3, p. 66{]}.}\end{document}")
    assert list(compare(markdown, latex)) == []
    assert list(compare(markdown, latex.replace("66", "65"))) == [
        Difference("citation pinpoint VP26", "changed", "AppendixQ.3,p.66", "AppendixQ.3,p.65")]


EXAMPLE_BODY = ("Start with three objects and then add two more objects. The total is $3+2=5$. "
                "This is the addition step of the proof with the objects counted individually.")


def test_worked_example_floor_counts_major_sections_and_calculations(tmp_path):
    main = "".join(f"\n## Result {n}\n\n**Proposition {n}.** Addition counts a disjoint union.\n"
                   for n in range(1, 6))
    short = ("# Paper\n" + main + "\n### 5.1 A worked example †\n\n" + EXAMPLE_BODY
             + "\n\n### 5.2 Example\n\n"
             + "This illustration has ample words but merely repeats the proposition with letters "
               "and assigns a possible input $n=3$ without doing any mathematical work here.\n"
             + "\n## Appendix A. Proofs\n\n**Proof.** Count the objects.\n")
    config = limits()
    first = round_data(tmp_path, 1, short)
    put(first / "round.json", dict(version=1, layout_limits=config))
    finding, = open_layout(first, dict(layout_limits=config))
    assert "Worked examples: 2 required, 1 found." in finding["blocker"]
    assert "Result 1 (line 3)" in finding["blocker"]
    assert "Result 5" not in finding["blocker"]
    assert "Appendix" not in finding["blocker"]
    frozen = round_limits(limits({"sections_per_example": 0}), dict(layout_limits=config))
    with pytest.raises(PipelineError, match="2 required, 1 found"):
        preflight(first, short, layout_limits=frozen)

    at_floor = short.replace("## Result 2", f"*Example.* {EXAMPLE_BODY}\n\n## Result 2")
    preflight(first, at_floor, layout_limits=config)
    assert list(exposition_warnings(at_floor, layout_limits=config)) == []
    for other in ({"sections_per_example": 0}, {"reject_formal_language": True}):
        preflight(first, short, layout_limits=other)

    put(first / "disposition.json", dict(owner_rulings=[dict(id=finding["id"], decision="reject")]))
    moved = short.replace("# Paper\n", "# Paper\n\nAn unrelated opening paragraph.\n")
    second = round_data(tmp_path, 2, moved)
    assert open_layout(second, dict(layout_limits=config)) == []
    assert verify_layout(moved, moved, config, waived=waivers(second)) is None


@pytest.mark.parametrize("formula", [
    r"n \ge 2", "x^2+y^2=z^2", "a_1 < b", r"\sum_{i=1}^n a_i = S",
    r"\sum_{i=1}^{n+2} a_i = S", "a_{2+3} < b", "n+2 < 5",
    r"8\equiv2\pmod{n}", r"\binom{n}{2}=10",
])
def test_symbolic_restatements_do_not_count_as_examples(formula):
    from manuscript_layout import example_inventory

    draft = f"# Paper\n\n## Example\n\n{EXAMPLE_BODY.replace('3+2=5', formula)}\n"
    assert example_inventory(draft)[1] == []
    assert [draft[a:b].splitlines()[0] for a, b in example_inventory(
        draft.replace(formula, "3+2=5"))[1]] == ["## Example"]


@pytest.mark.parametrize("lead", [
    "**Example.**", "**Worked example.**", "**Example 1.**",
    r"\paragraph{Worked example}", r"\textbf{Example}.", r"\noindent\textbf{Example.}",
])
def test_run_in_examples_include_separate_displays_and_stop_at_the_next_block(lead):
    from manuscript_layout import example_inventory

    tex = lead.startswith("\\")
    prefix = "\\begin{document}\n\\section{Main}\n\n" if tex else "# Paper\n\n## Main\n\n"
    end = ("\\begin{theorem} The identity follows. \\end{theorem}\n" if tex else
           "**Theorem (main).** The identity follows.\n")
    body = EXAMPLE_BODY.replace("$3+2=5$.", "\n\n$$3+2=5$$\n\n")
    draft = f"{prefix}{lead} {body}\n\n{end}"
    assert [draft[a:b].strip() for a, b in example_inventory(draft)[1]] == [f"{lead} {body}"]
    boundary = (r"\noindent\emph{Remark.}" if tex else "**Remark.**")
    for marker in (end, boundary, "\\subsection{Aside}" if tex else "### Aside",
                   "\\begin{proof}" if tex else "**Proof.**", lead):
        split = draft.replace("$$3+2=5$$", marker + "\nContinue the argument below.\n\n$$3+2=5$$")
        # A second example lead legitimately owns the display it introduces.
        spans = example_inventory(split)[1]
        assert all(a != split.index(lead) for a, _ in spans)
        if marker != lead:
            assert spans == []


def test_major_sections_are_invariant_under_prose_wrapping():
    from manuscript_layout import example_inventory

    draft = ("# Paper\n\n## Background\n\nThe argument applies Theorem 1 in this case.\n\n"
             "## Discussion\n\nTheorem 1 gives a different bound in this case.\n\n"
             "## Main\n\n**Theorem (main).** The bound holds.\n\n"
             "## Special case\n\n> **Lemma 2.** The bound holds here.\n\n"
             "## Application\n\n**Theorem H.2.** The bound holds there.\n")
    wrapped = draft.replace("applies Theorem", "applies\nTheorem")
    for text in (draft, wrapped):
        assert [title for _, _, title in example_inventory(text)[0]] == ["Main", "Special case", "Application"]


def test_example_waiver_lapses_when_more_examples_are_missing(tmp_path):
    main = "".join(f"\n## Result {n}\n\n**Proposition {n}.** Addition counts a disjoint union.\n"
                   for n in range(1, 6))
    text = "# Paper\n" + main + "\n### Worked example\n\n" + EXAMPLE_BODY + "\n"
    state = dict(layout_limits=limits())
    first = round_data(tmp_path, 1, text)
    finding, = open_layout(first, state)
    put(first / "disposition.json", dict(owner_rulings=[dict(id=finding["id"], decision="reject")]))
    moved = round_data(tmp_path, 2, "Introductory note.\n\n" + text)
    assert open_layout(moved, state) == []
    worse = round_data(tmp_path, 3, "# Paper\n" + main)
    new, = open_layout(worse, state)
    assert "2 required, 0 found" in new["blocker"]
    assert new["id"] != finding["id"]


def test_concrete_objects_can_show_a_worked_construction():
    from manuscript_layout import example_inventory

    text = ("# Paper\n\n## Example\n\nTake the column $(1,0,1)$ as the concrete input for the row operation. "
            "Adding the last entry to the middle entry gives the column $(1,1,1)$, "
            "illustrating the claimed effect on the middle coordinate.\n")
    assert [text[a:b].splitlines()[0] for a, b in example_inventory(text)[1]] == ["## Example"]
    assert example_inventory(text.replace("$(1,1,1)$", "$(a,b,c)$"))[1] == []


@pytest.mark.parametrize("attachment", [
    "$$3+2=5$$",
    "| Operation | Result |\n| --- | --- |\n| Addition | $3+2=5$ |",
])
def test_run_in_example_keeps_attached_work_and_leaves_later_discussion_optional(attachment):
    from manuscript_layout import example_inventory
    from run_pipeline import optional_material_counts

    start = "# Paper\n\n## Alternative proof †\n\n"
    example = ("**Example.** Start with three objects and add two more objects. The calculation is below.\n\n"
               + attachment + "\n\n"
               "The result illustrates how the proof counts a union by adding the sizes of its parts.")
    draft = start + example + "\n\n" + "Discussion " * 425 + "\n"
    assert [draft[a:b].strip() for a, b in example_inventory(draft)[1]] == [example]
    assert optional_material_counts(draft, protect_examples=True)[0] == 427

    empty = start + "**Example.**\n\n" + "Discussion " * 25 + "$2<3$.\n"
    assert example_inventory(empty)[1] == []


def test_example_waiver_covers_improvement_at_revision_preflight(tmp_path):
    from review_revision import ruling_binding
    from run_pipeline import input_hash

    def paper(count):
        return "# Paper\n" + "".join(
            f"\n## Result {n}\n\n**Proposition {n}.** Addition counts a disjoint union.\n"
            for n in range(1, count + 1))

    root = tmp_path / "release-review"
    state = dict(layout_limits=limits())
    first = round_data(root, 1, paper(5))
    put(first / "round.json", {"version": 1, **state})
    row, = open_layout(first, state)
    ruling = dict(id=row["id"], decision="reject", reason="Review the example when ready.")
    held = dict(status="held", version=1, blockers=[row["blocker"]],
                manuscript_sha256=input_hash(first / "inputs/manuscript.md", "owner ruling"))
    put(first / "disposition.json", held)
    form = tmp_path / "decisions" / "form.json"
    put(form, dict(owner="Editor", entries=[ruling], binding=ruling_binding(root, held, [ruling])))
    digest = input_hash(form, "owner ruling")
    form.rename(form.with_name(digest))
    put(first / "disposition.json", dict(owner_rulings=[dict(ruling, owner_form_sha256=digest)]))

    better = paper(5) + "\n### Worked example\n\n" + EXAMPLE_BODY + "\n"
    preflight(first, better, layout_limits=state["layout_limits"])
    assert verify_layout(better, better, state["layout_limits"], waived=waivers(first, include_current=True)) is None
    second = round_data(root, 2, better)
    assert open_layout(second, state) == []
    with pytest.raises(PipelineError, match="3 required, 0 found"):
        preflight(first, paper(9), layout_limits=state["layout_limits"])


@pytest.mark.parametrize("calculation", [
    r"\begin{aligned}3+2&=5 \\ 5+1&=6\end{aligned}",
    r"\begin{align*}3+2&=5 \\ 5+1&=6\end{align*}",
    r"8\equiv2\pmod{3}",
    r"17\bmod5=2",
    r"\binom{5}{2}=10",
    r"1\,000+5=1\,005",
])
def test_concrete_calculation_notation_counts(calculation):
    from manuscript_layout import example_inventory

    body = EXAMPLE_BODY.replace("$3+2=5$.", "shown here.\n\n")
    display = calculation if calculation.startswith(r"\begin{align*}") else f"$${calculation}$$"
    text = "# Paper\n\n## Worked example\n\n" + body + "\n\n" + display + "\n"
    assert [text[a:b].splitlines()[0] for a, b in example_inventory(text)[1]] == ["## Worked example"]


PROOF_POLICY_PAPER = """# Paper

## Introduction

The classical estimate is due to Doe [1].†

## Notation

A dagger marks statements taken from or compared with other work and outside the formal check. Examples, illustrations and motivating remarks are informal and outside the checked argument.

## Main result

**Proof.** Apply the identity.

∎

**Example.** Take two equal inputs.

## Sources and checking

As explained in Notation, the dagger marks comparisons with or attributions to other work outside the formal check. A proof assistant checked the identity.
"""


@pytest.mark.parametrize("change, expected", [
    (lambda text: text, []),
    (lambda text: text.replace("## Notation", "## A later section"), ["dagger-notice"]),
    (lambda text: text.replace("∎", ""), ["proof-end"]),
    (lambda text: text.replace("Apply the identity.\n\n∎", "Apply ∎ the identity."), ["proof-end"]),
    (lambda text: text.replace("**Example.**", "**Example.** †"), ["example-dagger"]),
    (lambda text: text.replace("As explained in Notation", "In this paper"), ["dagger-notice"]),
    (lambda text: text.replace("## Notation\n\n", "").replace("in Notation", "in the first section"), []),
])
def test_new_manuscript_preflight(change, expected):
    from review_layout import candidate_errors, review_admission_errors

    settings = limits({"sources_only_daggers": True, "sections_per_example": 0})
    manuscript = change(PROOF_POLICY_PAPER)
    for errors in (candidate_errors, review_admission_errors):
        assert [row.split("/")[1] for row in errors(manuscript, settings)
                if not row.startswith("layout/disclosure/")] == expected


def test_frozen_review_keeps_first_use_rule_and_does_not_require_square():
    from review_layout import candidate_errors

    fresh = limits({"sources_only_daggers": True})
    saved = {"layout_limits": {"require_first_dagger": True}}
    old = round_limits(fresh, saved)
    draft = "# Paper\n\n## Introduction\n\nAn old remark.†\n\n**Proof.** Apply the identity.\n"
    assert [row.split("/")[1] for row in candidate_errors(draft, old)] == ["first-dagger"]
    fixed = draft.replace("†", "†[^d]") + "\n[^d]: A dagger marks material outside the checked argument.\n"
    assert candidate_errors(fixed, old) == []


def test_typesetting_rejects_a_missing_square_and_accepts_a_proof_environment():
    settings = limits({"sources_only_daggers": True, "sections_per_example": 0})
    tex = r"""\begin{document}
\section{Introduction}
The classical estimate is due to Doe [1].\textdagger{}

\section{Notation}
A dagger marks statements taken from or compared with other work and
outside the formal check. Examples, illustrations and motivating remarks
are informal and outside the checked argument.

\section{Main result}
\begin{proof}
Apply the identity.
\end{proof}

\textbf{Example.} Take two equal inputs.

\section{Sources and checking}
As explained in Notation, the dagger marks comparisons with or attributions
to other work outside the formal check. A proof assistant checked the identity.
\end{document}
"""
    verify_layout(PROOF_POLICY_PAPER, tex, settings)
    lost = tex.replace(r"\begin{proof}", r"\textit{Proof.}").replace(r"\end{proof}", "")
    with pytest.raises(PipelineError, match="proof-end"):
        verify_layout(PROOF_POLICY_PAPER, lost, settings)


@pytest.mark.parametrize("square", ["∎", r"\qed", r"\qedsymbol", "$∎$", r"$\blacksquare$"])
def test_preflight_rejects_an_extra_square_inside_a_tex_proof(square):
    from review_layout import candidate_errors

    settings = limits({"sources_only_daggers": True, "sections_per_example": 0})
    tex = r"""\begin{document}
\section{Notation}
A dagger marks claims from other work outside the formal check. Examples, illustrations and motivation are informal.

\section{Result}
\begin{proof} The identity follows. SIGN \end{proof}

\section{Sources and checking}
As explained in Notation, the dagger marks source claims outside the formal check.
\end{document}
"""
    assert candidate_errors(tex.replace("SIGN", r"\qedhere"), settings) == []
    errors = candidate_errors(tex.replace("SIGN", square), settings)
    assert [row.split("/")[1] for row in errors] == ["proof-end"]
    assert "Line 6" in errors[0]


@pytest.mark.parametrize("notice", [
    "† marks claims from other work outside the formal check. Examples, illustrations and motivation are informal.",
    "A dagger marks claims from other work. Examples are informal.",
    "† denotes claims drawn from the literature. Examples are informal.",
])
def test_notation_accepts_short_explanations(notice):
    from review_layout import candidate_errors

    settings = limits({"sources_only_daggers": True, "sections_per_example": 0})
    introduction, _, notation = PROOF_POLICY_PAPER.partition("## Notation\n\n")
    _, separator, rest = notation.partition("\n\n")
    manuscript = introduction + "## Notation\n\n" + notice + separator + rest
    assert candidate_errors(manuscript, settings) == []
    missing = manuscript.replace(notice, "A dagger marks claims from other work.")
    assert any(row.startswith("layout/dagger-notice/") for row in candidate_errors(missing, settings))


def test_level_one_sections_can_put_the_notice_at_the_end_of_the_introduction():
    from review_layout import candidate_errors

    settings = limits({"sources_only_daggers": True, "sections_per_example": 0})
    manuscript = (PROOF_POLICY_PAPER.removeprefix("# Paper\n\n").replace("## Notation\n\n", "")
                  .replace("## ", "# ").replace("in Notation", "in the Introduction"))
    assert candidate_errors(manuscript, settings) == []
    misplaced = manuscript.replace("# Main result\n\n", "").replace(
        "A dagger marks statements", "# Main result\n\nA dagger marks statements")
    assert any(row.startswith("layout/dagger-notice/") for row in candidate_errors(misplaced, settings))


@pytest.mark.parametrize("lead", ["**Proof.**", "*Proof of the identity.*", "### Proof of the identity\n\n"])
def test_proof_end_check_ignores_bare_proof_of_concept_prose(lead):
    from review_layout import candidate_errors

    settings = limits({"sources_only_daggers": True, "sections_per_example": 0})
    manuscript = PROOF_POLICY_PAPER.replace("**Proof.**", lead).replace(
        "**Example.**", "Proof of concept: a remark.\n\n**Example.**")
    assert candidate_errors(manuscript, settings) == []
    assert [row.split("/")[1] for row in candidate_errors(
        manuscript.replace("∎", ""), settings)] == ["proof-end"]


@pytest.mark.parametrize("lead", ["**Example.**", "*Illustration.*", "**Motivation.**"])
def test_dagger_on_a_claim_is_distinct_from_the_example_label(lead):
    from review_layout import candidate_errors

    settings = limits({"sources_only_daggers": True, "sections_per_example": 0})
    manuscript = PROOF_POLICY_PAPER.replace("**Example.** Take two equal inputs.",
                                          f"{lead} By Strassen's theorem†, take two equal inputs.")
    assert candidate_errors(manuscript, settings) == []
    marked_label = manuscript.replace(lead, lead + " †")
    assert [row.split("/")[1] for row in candidate_errors(marked_label, settings)] == ["example-dagger"]


def test_cleanup_preserves_prose_labels_without_inventing_daggers():
    from run_pipeline import clean_exposition

    draft = "## Main result\n\n**Example.** Take two equal inputs. (not formalized)\n"
    cleaned, _, _ = clean_exposition(draft, sources_only_daggers=True)
    assert cleaned == draft.replace(" (not formalized)", "")
    legacy, _, _ = clean_exposition(draft)
    assert "inputs.†" in legacy


CITED_ONLY_NOTICE = ("A sentence that cites a source reports that work and is outside the formal check. "
                   "Examples and motivation are informal and unmarked.")
UNCITED_NOTICE = ("† marks claims from other work with no source cited in that sentence. "
                  "These claims are also outside the formal check.")


def paper_with_citation_notice(notice):
    beginning, _, notation = PROOF_POLICY_PAPER.partition("## Notation\n\n")
    _, _, rest = notation.partition("\n\n")
    return (beginning.replace("[1].†", "[1].") + "## Notation\n\n" + notice + "\n\n" + rest).replace(
        "the dagger marks comparisons with or attributions to other work outside the formal check.",
        "reports of other work are outside the formal check.")


@pytest.mark.parametrize("with_dagger", [False, True])
def test_uncited_dagger_policy_at_gate_and_review_admission(with_dagger):
    from manuscript_layout import candidate_findings
    from review_layout import review_admission_errors

    manuscript = paper_with_citation_notice(CITED_ONLY_NOTICE)
    notice = CITED_ONLY_NOTICE
    if with_dagger:
        manuscript = manuscript.replace("Doe [1].", "Doe [1]. A related bound is due to Smith.†")
        notice += " " + UNCITED_NOTICE
    settings = {"sources_only_daggers": True, "uncited_only_daggers": True, "sections_per_example": 0}
    for checks in (lambda draft: [f.check for f in candidate_findings(draft, settings)],
                   lambda draft: [row.split("/")[1] for row in review_admission_errors(draft, settings)]):
        assert checks(manuscript.replace(CITED_ONLY_NOTICE, notice)) == []
        assert checks(manuscript.replace(CITED_ONLY_NOTICE, "")) == ["dagger-notice"]
        if with_dagger:
            assert checks(manuscript) == ["dagger-notice"]
    if with_dagger:
        incomplete = manuscript.replace(CITED_ONLY_NOTICE, UNCITED_NOTICE + " Examples are informal.")
        assert [row.split("/")[1] for row in review_admission_errors(incomplete, settings)] == ["dagger-notice"]


def test_saved_source_only_round_keeps_its_notice_requirement():
    from review_layout import review_admission_errors

    saved = {"sources_only_daggers": True, "sections_per_example": 0}
    fresh = dict(saved, uncited_only_daggers=True)
    manuscript = paper_with_citation_notice(CITED_ONLY_NOTICE)
    assert review_admission_errors(manuscript, fresh) == []
    old = round_limits(fresh, {"layout_limits": saved})
    assert [row.split("/")[1] for row in review_admission_errors(manuscript, old)] == ["dagger-notice"]
    assert review_admission_errors(PROOF_POLICY_PAPER, old) == []


def test_cited_claim_survives_claim_and_citation_checks_without_a_dagger():
    from citation_inventory import inventory
    from claimcheck import new_claims

    sentence = "The classical estimate is due to Doe [Doe20]."
    manuscript = paper_with_citation_notice(CITED_ONLY_NOTICE).replace("The classical estimate is due to Doe [1].", sentence)
    manuscript += "\n## References\n\n[Doe20] J. Doe. An estimate. Example Press, 2020. https://example.org/estimate\n"
    rows = inventory(manuscript, manuscript, settling=True)["occurrences"]
    assert [(row["claim"], row["urls"]) for row in rows if row["key"] == "Doe20" and row["kind"] == "key"] == [
        ("The classical estimate is due to Doe [Doe20]", ["https://example.org/estimate"])
    ]
    assert [item.text for item in new_claims(manuscript.replace(sentence, ""), manuscript)] == [sentence]
