# Restore mathematical content lost during gatefix

Work in `{{folder}}`. Use no web. Read `{{assembly_out}}` and `gatefix-log.md` for the accepted gatefix, the draft under `previous/` for the old wording, and the staged reports under `gate/` and `original-gate/` (if present) for findings. Use the staged evidence and relevant Lean files under `{{archive_path}}` read-only.

{{exclusions}}

Write only `{{repair_output}}`, a JSON array containing exactly one decision for every item below. Preserve the accepted corrections and restore the lost reasoning and qualifications in one to three sentences. Use the original wording where it fits the current draft and the findings.

When restoring a proof step, preserve its explicit attribution to a classical or previously published result or method and any supported source citation. Restore stated distinctions between what works, what fails, and why.

- To restore an item, use `{"item": 1, "action": "restore", "text": "Restored sentence.", "anchor": "Exact sentence from the current draft.", "mode": "insert_after"}`. Copy a unique full anchor sentence exactly from `{{assembly_out}}`, including punctuation and any internal line breaks. Use `replace_anchor` only when that exact sentence is the item's weakened best match, and carry its retained content into the replacement. The runner defaults to inserting after any other valid anchor. Escape backslashes and line breaks for JSON.
- If a finding requires omitting the content, use `{"item": 1, "action": "keep_removed", "finding": "Exact quoted passage from the finding", "reason": "Item-specific explanation of why the finding requires this omission."}`. Quote at least 30 characters from one finding passage that overlaps the old sentence or names its section. Identify the affected mathematical content in the reason.

## Repair items

{{candidates}}
