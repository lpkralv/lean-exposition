# Evidence-checked revision

Work in the current folder. Read only {{assembly_in}}, route.json, the local logic audit in report.md, the statements and proofs in units4.json, the independent review reports listed below, and relevant .lean files under {{archive_path}}. Use no web. Do the work yourself without spawning agents.

{{exclusions}}

{{review_reports}}

Check every audit and reviewer finding against the current exposition and the evidence in units4.json or the Lean. Apply a change only when the Lean or a computation supports it. For overlapping findings, record a decision for each and cross-reference any shared edit. If a finding's line has moved, locate its quotation before deciding whether it applies.

Classical antecedents must be named. Preserve the name of each classical or previously published result or method at the step that uses or follows it, along with any supported source citation. Restore missing names where the evidence supports them. Never present such a step as new. Keep stated distinctions between what works, what fails, and why.

Include or update one short “Role in the whole proof” paragraph. Follow the chain in route.json to the named main theorem. Open the cited Lean proofs and explain what each verified link passes forward. If the route is unavailable or a link fails verification, explain the part you can establish and where the trace stops. Record any changes in the edit log.

Use plain mathematical descriptions in the running text. Put Lean declaration names and line references only in the “Appendix: concordance” section. State once that a dagger (†) marks a claim outside the Lean formalization, and use † at each such claim. Remove repeated parenthetical status tags, `[read: ...]` markers, and internal notes or template material. Avoid workflow wording such as “the archive” and “this pipeline” in the exposition. Preserve the Overview after the statement and the Worked example, checking any changes against the mathematics.

Write {{assembly_out}} as a copy of {{assembly_in}} with the supported edits. Preserve correct content and keep every untouched line verbatim, in its original order. Leave the input files intact. Check the diff for unrelated edits.

Write revise-log.md with an entry for every finding, identified by the audit location or the reviewer and finding ID. Mark each `applied`, `rejected`, or `not applicable`. For applied findings, cite the Lean evidence or show the computation supporting the change. For rejected findings, cite the evidence you checked in units4.json or the Lean and explain why it does not support the finding. For inapplicable findings, explain why they do not apply to the current text. Record every edit with its location and exact old and new text. For an insertion, give its anchor and mark the old text as empty.

For each edit, add a standalone line such as `Edited old lines: 12-14, 21` using one-based line numbers and inclusive ranges in {{assembly_in}}. For a pure insertion, write `Edited old lines: none` and record its anchor. End the log with three separate count lines in the form "Applied: N", "Rejected: N", and "Inapplicable: N". Use actual whole numbers.
