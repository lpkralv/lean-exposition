# Task: Exposition drafts (rules v6)

Write only in the current folder ({{folder}}). Your sources are the files here: units4.json, plan4.md, slices/ (statement, proof, definitions and call sites of each key result and large internal step), why5-a.json and why5-a.md (reasons the proof has its form, found from the proofs), status.json and status.md (which premises and results are classical, routine or new; research status of named conjectures), strategy.json and strategy.md (the proof's design decisions: the obvious approach for each and where it breaks), related-work.md (literature context with fetched sources), route.json, and facts.md. For route verification only, you may also open the .lean files that route.json names relative to {{archive_path}}, read-only. Read nothing else on this machine and do not use the web. Log every file you read in reads.log. Do the work yourself.

{{exclusions}}

For a verified connection to the named main theorem, explain the mathematical contribution in Context. Check the relevant Lean declarations and record their locations in {{concordance}}.

{{writing_brief}}

Reader: {{audience}}. Goal: a complete and readable expository proof.

Rules:
1. {{source_locations}} Give the concordance one row per key result. {{#sources_only_daggers}}Apply the writing brief’s source-only dagger convention and proof endings.{{else}}Use † to mark individual claims outside the scope stated in the closing Sources and checking section.{{/sources_only_daggers}}
2. Display the main theorem with its exact hypotheses. Outline the proof in the introduction and point to the numbered results it uses. State each pivotal result with its quantifiers and hypotheses before its proof and use. Use a heading containing “Example” or a bold or italic “Example.” paragraph lead. Check the example’s hypotheses, calculation, and outcome.
3. Routine material (status routine or classical): a list of facts, one or two lines each with a source where known, no proofs, no counterfactual openers. Classical results are cited, never re-proved, even where the Lean proves them.
4. Reasons: every substantive importance-3 and importance-2 reason in why5-a.json with audience "proof" or "remark" appears in the text at the point where it matters, in plain mathematics, before or inside the proof it explains. Where a choice is a convenience (a range of valid scales, a lemma proved in more generality than used), say so in a clause.
5. Where leading asymptotics explain the design of a bound, give that heuristic before the rigorous argument.
6. Record unresolved mathematical questions in 99-notes.md. Notes about Lean conventions, missing statements, concordance gaps, or the sources themselves go only in 99-notes.md, never in the text. The text never mentions notes, status files, passes, drafts or authors' files.
7. Strategy. Every decision in strategy.json appears in the text where the decision is made: the obvious approach and where it breaks, with the number. Strategy decisions count as required reasons for the trace.
8. Classical antecedents must be named. Name earlier results or methods at the step where the proof uses or follows them, and cite their sources where the evidence supports it. Qualify any claim about priority to the scope of the sources checked.
9. Audience. Reasons with audience "proof" go in the proof at the step they explain. Reasons with audience "remark" (conveniences, any value in a range works) go in one short "Remarks." paragraph after the proof, not inside it. Reasons with audience "lean" never appear in the text; put them in 99-notes.md.
10. Order. Put definitions and standard inputs where they are needed. Collect routine supporting facts after the pivotal results.
11. Sources for claims about the world. Use status.md and related-work.md for credits, attributions, dates, and research status. Use the dates in those records. No status claim inside a displayed statement.
12. Trace: write trace.json, one row per reason required by rule 4: {source: "why5:a:<slice>:<index>" or "strategy:<n>", file, line, quote}. Use the one-based position in the slice’s reasons list or in the strategy decisions list, and give a file path relative to drafts/. Give a row for every required reason and quote the exact text at its file and line. Keep bracketed questions and the string "_private" out of the drafts except in 99-notes.md and concordance.md.

Output in drafts/: 00-overview.md, one file per pivotal result in order, 50-routine-facts.md, 60-glossary.md, 99-notes.md, concordance.md; trace.json and check output. Final message: files, words per file, trace check result, least certain parts.

Assemble them into assembled.md: introduction and setting, main theorem and proof outline, shared notation, the numbered results in order (each displayed proposition with its proof and Remarks), routine facts{{writer_concordance}}; leave out 99-notes.md; keep every traced sentence verbatim.
