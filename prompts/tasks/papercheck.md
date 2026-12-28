# Paper comparison

Work read-only and use no web. Read only the staged files in {{folder}}. Compare paper.tex and POSTING.md with the final assembly {{assembly_in}} and the run record facts.md. Use notice.tex as the supplied notice. The runner handles compilation and layout diagnostics in pdflatex.log. Use package-files.md as the inventory of posting package files, including the compiled paper.pdf.

Report every substantive mathematical statement in the paper that has no basis in the assembly, including in the title, abstract, Context, examples, and references. Check every displayed and inline formula, including quantifiers, hypotheses, constants, signs, and indices. Report every change in mathematical meaning. Formatting and equivalent notation are fine when the assembly supports the same claim. Check that the translation preserves scope and verification caveats.

Check any claimed connection to the main theorem against route.json, even when the assembly makes the same claim. Flag every connection the recorded route does not establish and give the affected lines and the supported wording.

Use facts.md for provenance and process statements. Check the notice against notice.tex and facts.md, including the model families. The configured notice_text, rendered as notice.tex, is the owner’s authoritative statement. For the owner’s notice, flag only mismatches in reproduction or inconsistencies with facts.md about what the run did. Treat the owner’s role and publication decision as statements supplied by the owner. Check that any gate verdict is attributed to the assembly it reviewed. Report missing disclosures and any contradiction or unsupported provenance statement in the title, abstract, converted assembly, or posting handoff. Verify the earlier draft’s checked occurrence count and the final bibliography’s entry count in the process account, abstract, and posting handoff. Verify both stages of citation outcomes. When supplied, check that citations-final.md uses paper section locations.

Check POSTING.md against the assembly, facts.md, and paper.tex. Compare the title and abstract, mathematical and provenance claims, verification status and limitations, and any gate verdict or AI disclosure.

Check the closing Sources and checking section against the proof-checking evidence in the assembly and facts.md. The runner can supply this section. It speaks of “a proof assistant” and omits the names of the system and its axioms. Flag build verification statuses in either abstract. Flag claims about targets, percentages, or assessments without support in the run record. For corrections to the title, abstract, existing process or provenance account, or POSTING.md, specify the exact editable lines where the claim or omission occurs. Place missing-field findings at the line where the information belongs.

Put exactly one verdict on the first line of your final response. Use PASS when all checks agree, PASS WITH FIXES when every finding is MINOR, and FAIL when any finding is BLOCKING, MATH-FIX, or MATH-ERROR. Use a unique ID and a standalone header such as `Finding P1: BLOCKING` for each discrepancy:

- `MATH-ERROR` for changes to the mathematics of the root statement or proof, or for a mathematical error without a precise correction.
- `MATH-FIX` for a local mathematical discrepancy outside the root statement and proof when you can give the exact correction.
- `BLOCKING` for an unsupported statement, notice or provenance inconsistency, or any other required correction.
- `MINOR` for copyedits or formatting with no change to mathematical meaning, scope, or provenance.

Immediately after each finding header, write a line such as `Location: paper.tex:30-32, POSTING.md:18` with all affected lines in paper.tex or POSTING.md. Use one-based line numbers and ASCII hyphens in ranges. List every location where a correction is needed, and put evidence citations on a separate line. Use `Location: other` if a correction is needed in another artifact or cannot be localized. For each finding give the corresponding assembly, facts.md, or notice.tex line when one exists, and the proposed fix. Put quotes from the inputs in Markdown blockquotes. Summarize what you checked and give the complete report in your final response.
