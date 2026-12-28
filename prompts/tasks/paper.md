# Release paper front matter and posting notes

Read only files in {{folder}} and the paths this brief names. Use no web. Read {{assembly_in}} for the mathematics and facts.md and notice.tex for the run and the owner's disclosures.

{{exclusions}}

Write title.md (one line of Markdown), abstract.md (Markdown paragraphs with dollar-delimited math), and POSTING.md. Edit paper-assembly.md only in the account directly under an existing heading titled How this document was produced, Process, or Provenance, ending before the next heading; preserve everything else exactly. The runner supplies the 11pt amsart layout from paper-preamble.tex, inlines the supplied notice, and converts the complete assembly to LaTeX. Use Markdown syntax that compiles and fix front-matter syntax without changing the wording if needed. Keep local paths out of the release text.

Before finishing, check the abstract and POSTING.md:

- Explain that this paper presents the statement from the formal proof. If stating the root theorem, retain every hypothesis, quantifier, and dependency that controls the conclusion. Check the conditions on the parameters, the objects being varied, and the scope of any uniformity against the assembly. Preserve the verified route's conditions and where verification stops if you discuss it.
- Copy both paragraphs of disclosures.md into abstract.md. They specify how the exposition was generated, the standard human-involvement disclosure from the supplied notice when present, the gate verdict for the assembled draft, unresolved findings when applicable, shared reviewer blind spots, the scope of checking, and the limits of the run record.
- Carry over any human-involvement disclosure in notice.tex that disclosures.md does not capture. Attribute it to the supplied owner notice. The publication decision in that notice is the owner's statement.
- Preserve both stages of citation counts, including unknown counts and unverified pinpoints. Keep the proof-checking disclosure in the closing Sources and checking section, using “a proof assistant” without naming the system or its axioms. The runner supplies that section when needed. Keep build verification statuses out of both abstracts. Include the public archive reference in the abstract and posting handoff when supplied.
- Use the common title and copy the complete abstract into POSTING.md under its Abstract heading. Follow posting-skeleton.md for the handoff fields, including the owner confirmations and placeholders. Keep verification and AI disclosures consistent with the abstract.

Keep each citation and its descriptive label exactly where the source has it. Preserve the citation syntax and surrounding punctuation. Never move a citation across a full stop.

Ground every claim in the abstract and POSTING.md in facts.md or the assembly. State targets, percentages, and assessments only when the run record supports them.

In the process account, state how many citation occurrences the initial check covered in an earlier draft and how many entries the final bibliography contains, using the Citation stage scope fields in facts.md. Give the final check outcomes separately, including unknown counts. In the POSTING.md Files section, list paper.tex, the compiled paper.pdf, and citations-final.md when supplied. Publication decisions and wider claims about the archive fall outside the scope of the automated run record.
