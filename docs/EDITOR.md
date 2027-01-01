# Editing with lean-exposition

This guide covers four decisions for the person responsible for an exposition. [Choose the theorem](#1-choose-the-root), [decide how to use earlier work](#2-extend-merge-or-write-anew), [rule on review findings](#3-adjudicate) and [choose reviewers](#4-mix-model-families). The examples come from the [VP ≠ VNP series](https://github.com/lpkralv/lean-exposition-papers/tree/main/vp-vnp) and omit identifying details. See the [user guide for installation and use](GUIDE.md) for commands.

## Automatic editing

Use `auto RUN_ID` for a policy-7 production run; add `--call-cap N` only to set a total call limit. Original quotations and exact replacements live in the run's `auto/gate/` directory. Review versions retain the proposed edits, the repair locators and the independent verdicts alongside the ordinary reader and delta receipts. The verifier checks each named mathematical repair against the frozen evidence. A mixed profile assigns verification to the other backend.

The driver places source-access limitations in the citation note. It sends unsupported primary attributions back for removal or secondary attribution. The owner form uses fixed publication questions with proposed defaults. Read `STOP.md` for the decision the owner can make. [Automatic release review](GUIDE.md#automatic-release-review)

## 1. Choose the root

A run covers the whole **closure** of its selected roots, counting shared lines once. The portable `run` refuses `[[interfaces]]`, so it cannot keep a released theorem as a statement and prune its proof; only the legacy target runner can. Rank candidates by **new lines**: closure lines outside the union of every released closure. Piece counts and closure size mislead.

1. Keep each released paper's `build/coverage.json` and list them in a release index (format in `README.md`, "Compare candidate roots").
2. Plan every candidate with `--coverage-index`; planning spends no model allowance. Read the `Indexed cone lines: N total, S shared, X new` line and any `Suggested [[interfaces]]` lines. "unknown" means a different or dirty source revision: rebuild at one commit. `python3 src/engine/root_coverage.py A/coverage.json B/coverage.json --coverage-index INDEX` compares saved candidates without rebuilding.
3. Search your own released papers for each candidate's statement. In the series, the crossing lemma (2,673-line closure) and the CN inequality (6,118) had zero new lines: an earlier run had explained its whole 7,820-line closure, which contained both, as Propositions 14 and 11. Neither was started.
4. Check standing: search for public accounts of the statement and of equivalent statements, and record them with `--standing-report` (schema: `src/engine/standing-report.schema.json`). A failed or empty search is unknown standing, never a novelty claim. Where accounts sketch the idea but skip the step, the treatment is `uncovered step`.
5. Weigh value against duplication and compute. Closure size is cost, not a gate. A key lemma of a big proof that nobody has explained ranks above a famous, much-studied problem.

Done when every candidate has a new-line count, a check against your own papers, a standing record, and a one-line value, duplication and compute verdict.

### Record the owner's decisions

For an interview, confirm the answers in conversation and use the [owner-answer commands](GUIDE.md#plan-and-estimate). The JSON schema below also accepts scripted input.

```sh
lean-exposition owner-decisions-form > decisions.json
lean-exposition plan --project . --root Example.result --owner-decisions decisions.json
```

Use `series` for shared answers. A list under `papers["Example.result"]` overrides matching questions for that primary qualified root. Leave an untouched row blank or remove it. For an explicit pending decision, use `status: "unresolved"`, enter the owner, ISO date and basis, and set `material: true` if release depends on the answer. The run's `SUMMARY.md` lists unanswered questions.

For an answered row, supply the private `value`, the exact permitted `wording`, and the stages allowed to receive it in `uses`. The stages are `draft`, `review`, `revision` and `credits`. The credit renderer accepts the credits and human-review questions. For example, this paper-level answer places a version label in the front matter.

```json
{
  "id": "version",
  "status": "answered",
  "owner": "A. Editor",
  "date": "2026-01-02",
  "basis": "Approved publication schedule",
  "value": "Edition A",
  "wording": "Edition A",
  "uses": ["draft", "review", "revision"]
}
```

Use `required` and `forbidden` for exact manuscript phrases. Put the title text in `wording` for a title and the complete Markdown heading there for an inline section. For title-only companions, use `value: "title-only"` and list the exact `titles`. Record the required availability notice and any obsolete links in the literal constraints. For omitted credits, use `value: "omit"`, give the drafting and review instructions in `wording`, and leave `credits` out of `uses`.

An affirmative credit, human-review, companion or reading answer needs a private evidence receipt at freeze and export. Set `receipt` to an object with an absolute local `path` and the file's `sha256`. The receipt JSON records the question `id`, the exact permitted wording in `claim`, `checked_by`, ISO dates `checked_on` and `valid_through`, and an `evidence` object with the documentary file's absolute `path` and `sha256`. For credits and human review the supporting document is a JSON attestation with an independently identified `issuer` and the exact `claim`. The verifier receives these two fields. Keep the receipt and attestation outside private handoff and decision directories. For companions include the covered `titles` when given in the answer. For a source reading include the edition's `pdf_sha256`. Set the source-edition answer's `value` to the immutable source PDF URL and its `pdf_sha256` to the file digest. Supply that PDF with `--source-pdf`. Each check reopens the local receipt and its supporting record. The release readers judge whether the manuscript's claims follow from the evidence.

Use `owner-answer RUN_ID --form amendment.json` to date a replacement and bind the current decision digest in `supersedes`. A scripted amendment supplies the same binding and a later date or confirmation time. Supply `--amend-owner-decisions FILE` at first freeze or with `review RUN_ID --revision MANUSCRIPT`. An accepted amendment starts a fresh review of its candidate, even when the manuscript bytes match the previous version. The usual release approval applies to the reviewed version.

## 2. Extend, merge, or write anew

- **Zero new lines:** cite the earlier paper; start nothing.
- **Few new lines, or mostly explained:** extend the earlier paper. Map each new declaration (name, file:line) to either "explained in paper P, Prop. n" or a proposed new statement with its proof material. Write only the new sections, keep earlier statements byte-identical, then review the whole new version with readers pointed at the new material. A price inequality with 377 new lines, 231 of them from the closure of a single proposition, became four propositions and a theorem added to its earlier paper; Propositions 1a–26 stayed byte-identical except one word a reviewer caught. A field alternative with 1,446 new lines became a companion that cites the earlier papers for every step they already explain.
- **Too big to hand-write:** run the pipeline on it, then merge the result with the related paper when both explain one argument. A circuit lemma with over 9,000 new lines went through the pipeline and was merged with the paper on a theorem from the same case of the proof; the shared Laurent application appears once, as Appendix A, and the merged paper supersedes the separate one.

For an extension or merged paper, plan a fresh run with `--root` for each result the paper covers. The build, dependency cone and line coverage span their union. Submit the full edited paper with `review RUN_ID --manuscript FILE --focus NOTE`. Name the new sections in the note and identify the earlier reviewed version. Every reader gets the same note and the complete paper. The adopted bytes become this run’s v1 comparison baseline. Earlier papers and their review histories stay in their original runs.

When the existing run already covers the new material, use `review RUN_ID --revision FILE`. Its frozen Lean evidence applies to the revision. A new focus note can accompany the revision. Compare the earlier paper separately if you need to verify which passages changed before adoption.

## 3. Adjudicate

Before dispatch, the configured literature worker fetches sources for every bibliography entry and cited numbered result, including references introduced by a revision. All readers receive the frozen citation ledger. A CORRECTED entry supplies the checked replacement. An UNVERIFIABLE entry records the limitation for adjudication. Inspect the passage and URL in `inputs/evidence/citation-verification.json` when ruling on a locator.

When configured, the senior reader reviews the hardest claim and the new material after the panel finishes. A panel model then consolidates and rules on all reports (`CONSOLIDATED.md`, `ADJUDICATION.md`). Check its work, or do it yourself for a manual round.

1. **Consolidate.** Merge duplicates under one ID with a class: D (false statement or mathematical defect), I (imprecision a reader trips on), S (style). For each, list the readers who raised it, the lines, and your check: CONFIRMED (verified in the text and, for mathematics, the Lean source), NOT CONFIRMED (say why), or JUDGEMENT. Add each reader's verdict in one line and a fix list in priority order tied to IDs.
2. **Rule** on every ID: accept, reject with a reason, or partly (say which part and why the rest goes). Rule on evidence, not votes. One reader of seven noticed that a proof used a lemma without checking its boundedness hypothesis; the Lean confirmed it and it was accepted. A finding that a statement is false is declined, with the evidence, unless the Lean confirms it; adopt its narrower wording anyway when that costs nothing. Settle disagreements with a derivation or a script: a referee's shortcut for a bound went in only after a separate check found it "right with qualifications", with the checked numbers; a constant in a ruling had been given at the wrong scale, and the exact recomputation caught it. Mark unresolved mathematics `contested`; the plugin holds it for a subject reader.
3. **Bind the reviser.** Each automated edit supplies `id` (accepted ruling), `old` (unique exact passage in the frozen manuscript) and `new` (replacement). An invalid or overlapping edit rejects the whole batch and the error identifies the ruling. The next attempt starts from the same bytes. Every ruling carries: no mathematics beyond what the Lean proves; statements unchanged unless a ruling changes them (check by script, with a negative control); citations only from checked entries, never invented; every declined finding logged with its reason.
4. **Delta.** Every accepted edit needs a **delta verdict**: each ruling DONE, PARTIAL or MISSING with lines; each changed or added statement checked against Lean; changes outside the rulings flagged; PASS or a FIX list. The plugin writes `DELTA.md` from `statements.json` and holds on a missing or negative verdict. A changed statement goes back to a claims reviewer.
5. **Second round.** Send the revised text to a fresh panel. Rewrites open gaps: on two papers the second round's adversarial reader found a fixable gap in the rewritten text (a premise dropped from a proposition, an unhandled empty input) while the Lean was fine. After v1 the plugin does not revise on its own: an accepted ruling holds the version until you submit edited Markdown with `--revision`.

Done when every finding ID has a ruling with its evidence, every accepted edit has a positive delta verdict, and the last round leaves no open defect.

### Owner rulings

An accurate disclosure that readers can see, such as “the external application is unverified by this build,” is a qualification. Record its scope and the passage where it appears. A misleading or missing disclosure needs an edit. The adjudicator can refer a nonmathematical judgment to the owner with `owner-decision`, for example whether to retain an attribution to an unavailable companion.

Generate the form with `lean-exposition owner-ruling-form RUN_ID --form ruling.json --owner NAME --id ID --decision require-fix --reason REASON`. Apply it with `lean-exposition review RUN_ID --owner-ruling ruling.json`. The form binds the finding, held disposition and manuscript to this run. Unverified citations require independent verification or removal and rereview.

Use `accept-as-qualification` to carry the limitation into the public README, `reject` to dismiss a referred finding with reasons, or `require-fix` to hold it until a reviewed revision repairs it. Every qualification requires a verbatim disclosure from the manuscript. A reader on a different model from the adjudicator must confirm its accuracy and visibility. The runner records the name and submission date in the version disposition. For a mathematical error, only `require-fix` is available. Independent proof verdicts, failed delta checks and accepted repairs still hold the release. Once the remaining blockers are clear, the owner approves the exact version and disposition with `approve-release`.

## 4. Mix model families

Readers from two model families catch different errors. On a mixed panel for one paper, only a Claude reader caught a Lean source range that clipped a proposition, while only Codex readers caught a misattributed regrouping step and a concordance citing an implication for a biconditional. On the next paper, only Claude readers caught the unchecked boundedness hypothesis above and a dropped identification with its credit, and a Codex reader supplied the derivation a proposition's congruence lacked. Another paper went through two Codex-only rounds. A final pass by a stronger Claude model then sharpened the Hilbert-space comparison that round 1 had raised: there the theorem settles nothing open, a claim the reviser had to derive and check. The pass also found that the "(not formalized)" tag implied unlabelled prose proofs were machine-checked when four took a different route from the Lean.

- With both subscription logins, plan with `--profile mixed`. Each adversarial, journal and cold-read pair has one Claude and one Codex reader. Codex reads for prose. The mixed profile then sends the hardest claim and new material to a senior reader on the drafting backend. Adjudication includes its numbered findings. If its report is missing, resume with `review RUN_ID` to fill the pending slot.
- To choose the senior model, copy the generated `models.toml` from a mixed-profile run and plan with `--models FILE`. Add a `[models.senior_reader]` table with a `backend` and your chosen `model`. In `[release]`, `senior = ["senior_reader"]` selects that model entry. In `[models.senior_reader]`, select a model available to your account. Omit the `senior` entry to use the seven-reader panel alone, as in the default Claude profile.
- Pipeline review, gate and grade panels can already run another family's CLI through the `template` backend and its `family` key. Release review accepts only the `claude` and `codex` backends, so a release reader from another family, such as DeepSeek, needs a new backend adapter.
- With one family only, call it a limitation in the report. Fresh contexts help, but they are not a second family; `round.json` records "Independent sessions within one model family."
