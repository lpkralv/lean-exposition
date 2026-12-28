# Release-gate recheck

Work read-only. Use no web. In {{folder}}, read the current draft `{{assembly_in}}`, `units4.json`, `strategy.json`, `scope.json`, `supply.json`, `route.json`, `facts.md`, the previous fix round's `gatefix-log.md`, and the unified draft diff `{{gate_diff}}`. Check claims about {{root}} against the relevant declarations and callers under {{archive_path}}.

{{exclusions}}

The runner rechecks internal run-file citations on the current draft. The body uses bibliography entries for literature citations. {{gate_source_locations}}

Read every report from gate round {{previous_round}}:

{{gate_reports}}

Use the runner's list of required findings and their original reports. The runner adds suffixes in report order when a referee repeats a finding ID.

{{required_findings}}

Check the writing brief on changed material and its neighbours. Use facts.md and the Lean evidence to check the closing Sources and checking section.

{{writing_brief}}

Check each entry in strategy.json’s hardest_steps against the outline, even if unchanged. List each model supplied for that step separately, with the lines that give its assumptions and computation. A missing or stated-only calculation is a BLOCKING finding. Apply this to each model even when another model for the same step is worked. Start its ID with RequiredExposition and name the missing model and step. For a null calculation, accept an outline that says what remains unexplained.

1. Check every listed finding. Read the authors' disposition and verify the correction in the current draft against Lean or a computation where relevant. Evidence that the current text already meets a requirement can resolve a finding. For a finding still open, state the correction the next fix should make, including the exact corrected text for a mathematical slip. A finding reported by two referees under two IDs needs two dispositions.
2. Review every changed or added line for new errors. Treat the new text listed under “Gatefix loss repairs” in `gatefix-log.md` as changed, even when the unified diff shows it as unchanged. Check deletions and surrounding text for errors caused by the edits, including broken definitions, cross-references, and mathematical dependencies. Use unchanged text as context for these checks.
3. Report a new finding about unchanged text only for mathematical correctness or a missing required part under the writing brief. Use `MATH-FIX` for a local correctness gap with a precise correction, including on unchanged text. Use `MATH-ERROR` for a gap in the root statement or proof or a gap without a precise correction. Keep presentation review focused on the edits.
4. Check that the proof account identifies the assumptions that remain and the constructions that supply other hypotheses. Check the claims against route.json and Lean, with exact source locations in {{concordance}}. Flag claims beyond the verified connections. Check changed rationales against Lean. For optional material edits or prior budget findings, recount the combined words of {{#worked_examples}}alternative proofs, related estimates, and other optional material, excluding worked examples.{{else}}unformalized examples, alternative proofs, and related estimates.{{/worked_examples}} Report their share of the total words excluding references and require cuts if it exceeds about 15%. The runner also adds a BLOCKING finding when labelled optional material exceeds 20%. When rechecking a runner word-count finding, resolve it only if the budget is met.

    When reviewing cuts or consolidation, check that the draft keeps one verified sentence for each distinct proof motivation, each failed-shortcut explanation, and each confirmed precedent or classical source the argument follows. Check that the edits keep existing attribution where supported and preserve stated distinctions between what works, what fails, and why. Keep reasons for individual steps beside those steps. Exclude these sentences from the optional word count. {{#worked_examples}}Retain the checked worked examples needed to meet the release floor when cutting redundant material.{{else}}Preserve one correct small worked example when cutting other examples or repeated history.{{/worked_examples}}

5. From the paper alone, check that the outline explains why the theorem holds and what each section contributes. Recheck the required parts under the writing brief, including why simpler approaches fail. Use a BLOCKING finding with an ID starting with RequiredExposition for missing or empty required exposition and ask the author to write it. Treat style preferences as minor. List the line ranges of marked passages that fall outside the four required parts and count them by their actual role. A marked share above 40% warrants a warning, independent of the optional-material count. If a required passage lacks markers or has misplaced markers, request a marker correction without blocking on the markup.
6. If edits affect {{#worked_examples}}worked examples, verify that enough remain to meet the release floor and that their hypotheses, inputs, calculations, outcomes, and explanations{{else}}worked examples, verify that a small worked example remains and that its inputs, calculation, and explanation{{/worked_examples}} are correct.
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

Immediately below each new finding header, put `Scope: CHANGED` for additions, replacements, or issues caused by an edit, or `Scope: UNCHANGED` for an issue independent of the edits. For a finding solely about layout, length, wording, or citation format, add `Category: layout`, `Category: length`, `Category: wording`, or `Category: citation format` immediately below the scope. Follow with a standalone `Draft lines: 12-14, 21` field with the actual lines needing edits, evidence, and the proposed fix. Keep these fields together without an intervening blank line. For a local edit, also give a standalone `Draft sentence: EXACT CURRENT SENTENCE` field with the complete sentence, joining wrapped lines with spaces. Repeat that field for each sentence requiring an edit. Put quoted draft text in Markdown blockquotes. Give every issue that affects the verdict its own finding header or resolution row. Use class labels in finding headers only. Report what you checked and put the complete report in your final response.
