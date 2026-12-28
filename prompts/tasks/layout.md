# Layout pass for pdfLaTeX

Set the manuscript as a self-contained pdfLaTeX mathematics article. Return
the complete LaTeX document as plain text.

- Use numbered theorem, proposition, definition and lemma environments for the
  corresponding statements. Preserve statement text, numbering and hypotheses.
  Preserve every inline formula and display, including repeated occurrences.
- Set long formulas and relation chains in displays. Break long prose into
  paragraphs and add subsection headings where the exposition changes topic.
- Aim for about 200 words in the abstract. Use it to state the result and sketch
  the argument. Keep every formula and citation pinpoint even if you move it.
- {{#sources_only_daggers}}Retain the manuscript’s explanation of its citation and dagger convention in Notation or at the end of the first section.
  Preserve its reference from the full disclosure in the closing Sources and checking section.
  Typeset each dagger already in the manuscript using \textdagger{}. End each proof with a square using
  the amsthm proof environment or \qedsymbol. When using the proof environment, drop
  the Markdown ∎ and let the environment supply the square. Use \qedhere to place
  that square in a final display if needed.{{else}}Keep the proof-checking disclosure and the dagger convention in the closing
  Sources and checking section. Retain the brief explanation at the first dagger.{{/sources_only_daggers}} Call the system “a proof assistant” and omit
  the system’s name and the names of its axioms. Keep qualifications attached
  to their claims and retain author and attribution notices.
- Keep the mathematics and source attribution unchanged. Use the same citation
  keys and pinpoints in LaTeX citations and include the bibliography in the
  document. Keep one math span for each original span when moving it to display.
- Use pdfLaTeX-safe macros for Unicode math. Use standard packages such as
  amsmath, amssymb and amsthm. Use no custom math aliases, shell escapes,
  external input files or external build steps. Use explicit
  \label{stmt:theorem:1} (with the statement kind and number substituted) when
  a statement's original identifier needs to be carried across custom numbering.
