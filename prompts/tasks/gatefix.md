# Release fixes

Work in {{folder}}. Use no web. Do the edits yourself. Read {{assembly_in}}, units4.json, strategy.json, scope.json, supply.json, audit2-report.md, citation-check.md, route.json, facts.md, the gate reports listed below, and relevant Lean files under {{archive_path}} read-only.

{{release_checks_note}}

{{exclusions}} Use citation-check.md to flag excluded sources without opening or relying on them.

{{gate_reports}}

Address every `MATH-FIX` first. Check the prescribed text against Lean or a computation and apply it exactly. For each correction, record the referee report, finding ID, applied disposition, and evidence in `gatefix-log.md`, with the exact old and new text. If prescribed corrections conflict or fail verification, record the conflict and evidence under each affected ID for the next referee round.

When a correction concerns an example, an explanation, or an application of a proposition, repair that passage while preserving the proposition's scope. Before accepting an edit to a statement, check whether it adds a hypothesis, such as a normalization, or weakens a conclusion. Where a reported flaw genuinely requires such a change, identify the flaw in the original result and record the justification in the fix log.

Read {{lint_reports}} if present. Use the quoted lines to locate and fix prohibited provenance wording in the exposition. For manuscript or posting findings, check whether the wording came from the exposition.

The runner adds line-numbered BLOCKING findings for citations to internal run files. Use those files as evidence in the edit log.

Address every actionable item. Check mathematical edits against the Lean or a computation. Remove internal workflow wording while preserving the information readers need. Verify attribution and declaration locations. Remove wording that attributes checking to people or calls it manual. Avoid priority claims without evidence.

{{writing_brief}}

{{source_locations}} {{#sources_only_daggers}}Apply the writing brief’s source-only dagger convention and proof endings.{{else}}Use † for claims outside the scope stated in the closing Sources and checking section.{{/sources_only_daggers}}

Apply the corrections supported by citation-check.md. Narrow or remove unsupported claims. Mark unconfirmed pinpoints as unverified or remove them. Where reports overlap or disagree, give a disposition for each item and explain how you resolved the evidence.

Classical antecedents must be named. Name each classical or previously published result or method explicitly at the step that uses or follows it. Cite its source where citation-check.md supports the attribution. Never present such a step as new.

Write {{assembly_out}}. Repair missing required parts under the writing brief. Keep existing required passages in place and at their full extent. When a claim is false, correct it or remove the false claim. Give the concrete consequence of each substantive hypothesis beside the hypothesis, with any extra conditions it needs. Explain why each conclusion or quantitative feature has its stated form and what it buys. Use the role section for verified callers and hypothesis suppliers, checking against scope, supply, route and the cited proof files. Record exact source locations in {{concordance}}.

If there is separate Context beyond the material required in the writing brief, keep it within about one third the length of the statement and proof. Exclude notation tables, references, the process account and optional examples. Cut only surplus Context to meet that budget. Beginning in round 2, the runner compares statement-and-proof words cumulatively against the accepted round-1 output. In round 1 it compares whole drafts excluding references. The maximum drop is {{proof_shrink_limit}}. Narrow abstract promises the body cannot deliver.

Count the {{#worked_examples}}combined words in optional alternative proofs, related estimates, and other optional material. Exclude worked examples from the optional word count, including those in mixed sections. Include other optional{{else}}words in optional unformalized examples, alternative proofs, and related estimates together, including{{/worked_examples}} passages in mixed sections. Apply the writing brief’s exemptions. Cut optional material until it accounts for at most about 15% of the final text's words excluding references. Keep the verification labels on any retained optional material. Address the runner’s BLOCKING finding for labelled optional material over 20% when present. The statement-and-proof shrink guard excludes labelled optional material. Record the optional and total word counts and the percentage in gatefix-log.md. Check rationales for the hypotheses, constants, and formulas against Lean and remove speculative explanations that the code does not support.

When cutting or consolidating material anywhere in the draft, keep each supported motivation, failed-shortcut explanation and classical attribution. Keep existing attribution at the proof step, correcting it when the saved citation check warrants a change. Preserve every stated, supported distinction between what works, what fails, and why. Keep reasons for individual steps beside those steps. Exclude these sentences from the optional word count. Keep {{#worked_examples}}the checked worked examples needed to meet the release floor and cut redundant material{{else}}one correct small worked example and cut redundant examples and repeated history{{/worked_examples}} as needed.

Keep unchanged lines verbatim when moving them, and log deletions and rewrites. Leave the inputs intact and check the diff against the intended changes.

Write gatefix-log.md with the report and ID or source line for each item. Mark it applied, rejected, or inapplicable. Give the reason and, for each edit, the location and exact old and new text. For each edit, add a standalone line such as `Edited old lines: 12-14, 21` using one-based line numbers and inclusive ranges in {{assembly_in}}. For a pure insertion, write `Edited old lines: none` and record its anchor. End with five separate count lines in the form "Applied: N", "Rejected: N", "Inapplicable: N", "Citations corrected: N", and "Citations removed: N". Use actual whole numbers.

## Minimal patches from round 2 onward

This is fix round {{gatefix_round}}. From round 2 onward, apply the smallest sentence-level patch that closes each actionable finding. For RequiredExposition and RewriteLoss findings, write the complete missing passage where the paper needs it. The sentence-patch rule applies to other findings even after a full panel review and takes precedence over general revision instructions above. Preserve surrounding sentences verbatim unless a necessary dependency repair is logged under that finding. Before writing, verify every changed mathematical clause against its exact Lean declaration and, for route claims, read the caller's body and signature to check which arguments it takes, which it constructs, and which hypotheses it requires. Record the final clause and the Lean file:line in gatefix-log.md.

For each necessary dependency repair, include a standalone line under its finding in the form `Dependency repair for r2/REFEREE/G1: EXACT OLD SENTENCE`. Use the actual round, referee model name, and finding ID (or the full carried reference from the resolution table). In the same log entry explain why the repair is necessary and give its location and exact new text. For an insertion, cite its anchor sentence and record the exact inserted text. The runner warns about changes outside cited sentences and logged dependency repairs, and retries a fix that changes more than {{sentence_change_limit}} of the incoming draft's sentences.

An explicit “not run by this pipeline” status satisfies the axiom-status disclosure; do not require an axiom check to be run.
