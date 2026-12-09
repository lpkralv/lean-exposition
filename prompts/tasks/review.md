# Independent review, round 0

Work read-only. Read only the staged inputs in {{folder}} and relevant .lean files under {{archive_path}}. Use no web. Do the review yourself without spawning agents.

Review {{assembly_in}}, an exposition of the Lean root {{root}}, as an expert reader who wants to understand why the proof works. Use units4.json for the Lean statements and proofs, scope.json for downstream uses, supply.json for how the archive supplies the hypotheses, and report.md for the local logic audit. Check the audit's claims against the evidence before relying on them.

Report findings you can support. Give each finding a unique ID within your report, a line number in {{assembly_in}}, the exact quotation at that location, the claim or gap, the supporting evidence, and the severity. For a missing idea, quote the nearest relevant passage.

- **wrong** means a claim is false. Cite the Lean declaration and file:line, or give a computation or counterexample.
- **overstatement** means a weaker claim holds. State what holds and give the evidence.
- **missing** means an idea needed to understand why the proof works or how the result is used is omitted or buried. Cite where the idea appears in the Lean or archive.
- **unsupported** means the exposition gives inadequate evidence for a literature, novelty, or history claim. Identify the gap in the attribution or evidence.

List the three to six ideas you consider the heart of the proof. Mark each as `yes`, `buried`, or `no` for whether the exposition conveys it. Give the location in the exposition, or null if absent.

Return one JSON object as your entire final response. The runner will save its findings and heart arrays in r0.json and its markdown string in r0.md. Keep the Markdown report under 1,500 words and use the same finding IDs in both formats.

- `findings` is an array of objects with `id`, `type` (wrong, overstatement, missing, or unsupported), `line`, `quote`, `claim`, `evidence`, and `severity` (breaks argument, local, or insight gap).
- `heart` is an array of objects with `idea`, `conveyed` (yes, buried, or no), and `where`.
- `markdown` is a JSON string containing the Markdown report.
