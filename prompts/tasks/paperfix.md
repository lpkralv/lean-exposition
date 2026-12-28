# Repair paper front matter and posting notes

Work only in {{folder}} and use no web. Read report.md, the previous-title.md, previous-abstract.md, previous-POSTING.md and previous-paper.tex snapshots, the assembly {{assembly_in}}, facts.md, notice.tex, and disclosures.md.

Apply the report's corrections in title.md, abstract.md, POSTING.md, and the existing process or provenance sections of paper-assembly.md. Change no other part of paper-assembly.md. Scope citation counts using facts.md. State how many occurrences the initial check covered in the earlier draft and how many entries the final bibliography contains. Report the final citation check outcomes separately and link only to shipped files. Write all three complete files, carrying forward unaffected wording. The runner renders the protected notice and checked assembly and compiles the new paper.

Keep all hypotheses and quantifier dependencies when stating the root theorem. Treat disclosure paragraphs as fixed text except for fields papercheck flagged; copy the corrected paragraphs into the Markdown abstract, and preserve any additional human-involvement disclosure attributed to the supplied notice. Use a single line of Markdown for the title and dollar-delimited math. Copy the common title and complete abstract to the matching fields of POSTING.md. Preserve the posting handoff structure and owner confirmation fields.

Leave minor findings outside the editable areas for the recheck; do not change mathematical text to address them.

Keep each citation and its descriptive label exactly where the source has it. Preserve the citation syntax and surrounding punctuation. Never move a citation across a full stop.

Ground the abstract and POSTING.md in facts.md and the assembly. Keep build verification statuses out of both abstracts. Leave the proof-checking disclosure in the closing Sources and checking section. It speaks of “a proof assistant” and omits the names of the system and its axioms. The runner handles layout and packages the compiled PDF.
