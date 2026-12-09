# Release-gate recheck

Work read-only. Use no web. In {{folder}}, read the current draft `{{assembly_in}}`, `units4.json`, `route.json`, `facts.md`, the previous fix round's `gatefix-log.md`, and the unified draft diff `{{gate_diff}}`. Check claims about {{root}} against the relevant declarations and callers under {{archive_path}}.

{{exclusions}}

The runner rechecks internal run-file citations on the current draft. The body uses bibliography entries for literature citations. Lean names and file:line references belong in the concordance appendix. The route axiom-status sentence gives the recorded status without a run-file citation.

Read every report from gate round {{previous_round}}:

{{gate_reports}}

Use the runner's list of required findings and their original reports. The runner adds suffixes in report order when a referee repeats a finding ID.

{{required_findings}}

1. Check every listed finding. Read the authors' disposition and verify the correction in the current draft against Lean or a computation where relevant. Evidence that the current text already meets a requirement can resolve a finding. For a finding still open, state the correction the next fix should make, including the exact corrected text for a mathematical slip. A finding reported by two referees under two IDs needs two dispositions.
2. Review every changed or added line for new errors. Treat the new text listed under “Gatefix loss repairs” in `gatefix-log.md` as changed, even when the unified diff shows it as unchanged. Check deletions and surrounding text for errors caused by the edits, including broken definitions, cross-references, and mathematical dependencies. Use unchanged text as context for these checks.
3. Report a new finding about unchanged text only for mathematical correctness. Use `MATH-FIX` for a local correctness gap with a precise correction, including on unchanged text. Use `MATH-ERROR` for a gap in the root statement or proof or a gap without a precise correction. Keep presentation review focused on the edits.
4. Check route claims against route.json, the Lean signatures, and the cited caller bodies. For each literature-style input, check its discharge status in the paragraph and the Lean declaration and file:line for its supplying proof or construction in the concordance. Use main_signature to identify the main theorem’s assumptions. State explicitly when the main theorem takes no hypothesis arguments. Require conditional wording only for those assumptions and an explicit statement when the archive discharges all recorded inputs. Verify unresolved source matches in the Lean or report where the evidence stops. Require one sentence on the chain’s axiom-check status using the Route axiom check field in facts.md. Attribute source reading to the automated process. Check changed rationales against Lean. For optional material edits or prior budget findings, recount the combined words of unformalized examples, alternative proofs, and related estimates. Report their share of the total words excluding references and require cuts if it exceeds about 15%. The runner also adds a BLOCKING finding when labelled optional material exceeds 20%. When rechecking a runner word-count finding, resolve it only if the budget is met.

    When reviewing cuts or consolidation, check that the draft keeps one verified sentence for each distinct proof motivation, each failed-shortcut explanation, and each confirmed precedent or classical source the argument follows. Check that the edits keep existing attribution where supported and preserve stated distinctions between what works, what fails, and why. Check that each sentence appears beside the proof step it explains. Exclude these sentences from the optional word count. Preserve one correct small worked example when cutting other examples or repeated history.

5. If edits affect the Overview, check that it still follows the statement and accurately explains the key steps in order.
6. If edits affect the Worked example, verify that a small example remains and that its inputs, calculation, and explanation are correct.
7. Classical antecedents must be named. For proof steps affected by the edits, check that the draft explicitly names the classical or previously published result or method at the step and cites its source where supported by the saved citation check. Read citation-check.md if staged and match its evidence to the claim. Check whether an edit misrepresents a classical or previously published step as new. Report a BLOCKING finding with Scope: CHANGED for missing attribution, a misleading claim of novelty, or a distinction lost through the edits.

Start your final response with exactly one verdict on its own line. Use PASS when all prior findings are resolved and there are no new findings. Use PASS WITH FIXES when all prior findings are resolved and all new findings are minor. Use FAIL when any prior finding remains open or a new finding requires correction.

Include a Markdown resolution table outside any code fence, with exactly one row for each listed finding. Use this format:

| Previous finding | Resolution | Evidence |
| --- | --- | --- |

In the first column copy the listed reference, for example `r1/referee-a/G1`, including any duplicate ID suffix. Use exactly `RESOLVED` or `NOT RESOLVED` in the second column. Give current draft lines and supporting evidence in the third column. For each NOT RESOLVED row, include `Draft lines: 12-14, 21` with the actual current lines needing edits. For a local edit, end the evidence cell with `Draft sentence: EXACT CURRENT SENTENCE` using the complete sentence and joining wrapped lines with spaces. Use separate new findings for additional sentences needing local edits. Keep each row on one line and escape pipe characters inside cells.

For each new finding, use a standalone header such as `Finding G1: BLOCKING` with a unique local ID and one of these labels:

- `MATH-ERROR` when the root statement or proof steps are mathematically wrong or differ from the Lean, or a mathematical error lacks a precise correction.
- `MATH-FIX` for a supporting claim or local mathematical slip you can correct precisely without changing the root statement or proof steps. Give the exact corrected text and Lean or computational evidence.
- `BLOCKING` for a required correction to the exposition.
- `MINOR` for a local edit that can wait until final citation checking or copyediting.

Immediately below each new finding header, put `Scope: CHANGED` for additions, replacements, or issues caused by an edit, or `Scope: UNCHANGED` for an issue independent of the edits. Follow with a standalone `Draft lines: 12-14, 21` field with the actual lines needing edits, evidence, and the proposed fix. For a local edit, also give a standalone `Draft sentence: EXACT CURRENT SENTENCE` field with the complete sentence, joining wrapped lines with spaces. Repeat that field for each sentence requiring an edit. Put quoted draft text in Markdown blockquotes. Give every issue that affects the verdict its own finding header or resolution row. Use class labels in finding headers only. Report what you checked and put the complete report in your final response.

An explicit “not run by this pipeline” status satisfies the axiom-status disclosure; do not require an axiom check to be run.
