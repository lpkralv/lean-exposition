# Evidence-checked revision

Work in the current folder. Read only {{assembly_in}}{{revise_concordance}}, strategy.json, scope.json, supply.json, route.json, facts.md,{{revise_audit}} the statements and proofs in units4.json, the independent review reports listed below, and relevant .lean files under {{archive_path}}. Use no web. Do the work yourself without spawning agents.

{{exclusions}}

{{review_reports}}

{{writing_brief}}

Check every {{revise_audit_findings}}reviewer finding against the current exposition and the evidence in units4.json or the Lean. Check every mathematical change against Lean or a computation. Apply editorial changes when they improve the exposition under the writing brief. For overlapping findings, record a decision for each and cross-reference any shared edit. If a finding's line has moved, locate its quotation before deciding whether it applies.

Classical antecedents must be named. Preserve the name of each classical or previously published result or method at the step that uses or follows it, along with any supported source citation. Restore missing names where the evidence supports them. Never present such a step as new. Keep stated distinctions between what works, what fails, and why.

Preserve the writing brief’s required passages in place. Explain verified mathematical links to the main theorem in the role section and record their Lean locations in {{concordance}}. {{source_locations}} {{#sources_only_daggers}}Apply the writing brief’s source-only dagger convention and proof endings.{{else}}Use † for claims outside the scope stated in the closing Sources and checking section.{{/sources_only_daggers}} Check any revised examples against the mathematics.

Write {{assembly_out}} as a copy of {{assembly_in}} with the supported edits. Preserve correct content and keep every untouched line verbatim, in its original order. Leave the input files intact. Check the diff for unrelated edits.

Write revise-log.md with an entry for every finding, identified by the audit location or the reviewer and finding ID. Mark each `applied`, `rejected`, or `not applicable`. For applied findings, cite the Lean evidence or show the computation supporting the change. For rejected findings, cite the evidence you checked in units4.json or the Lean and explain why it does not support the finding. For inapplicable findings, explain why they do not apply to the current text. Record every edit with its location and exact old and new text. For an insertion, give its anchor and mark the old text as empty.

For each edit, add a standalone line such as `Edited old lines: 12-14, 21` using one-based line numbers and inclusive ranges in {{assembly_in}}. For a pure insertion, write `Edited old lines: none` and record its anchor. End the log with three separate count lines in the form "Applied: N", "Rejected: N", and "Inapplicable: N". Use actual whole numbers.
