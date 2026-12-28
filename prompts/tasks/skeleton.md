# Task: classical skeleton sentence for the thesis

Work only in the current folder; write skeleton.md and assembly-edits.json. Read {{assembly_in}} (an exposition of the Lean theorem {{root}}), lit.md (its per-idea literature search) and digest-v7.md / digest-v7.json. Use the web. Do the work yourself.

{{exclusions}} Skip excluded results and list only their titles.

In the introduction, tell the reader which classical argument the proof's overall structure follows. Name classical facts used by individual steps where they apply.
1. From the exposition's proposition chain, describe the proof's global structure in three to five lines (what is assumed, what auxiliary function is formed, what property of it is proved, how the contradiction or conclusion comes).
2. Find the classical theorem or argument with that same global structure in the standard references in the relevant field. Fetch and cite at least two (author, title, section or chapter, year, URL). Say precisely what the classical version proves and which steps of this proof are the classical argument and which are not (Lean-specific choices, different constructions or hypotheses).
3. Write one or two sentences for the thesis: name the classical argument the proof follows, cite it, and say what differs. Return them in assembly-edits.json as one insertion after the thesis paragraph in the proof outline, inside its required-passage markers.
skeleton.md: the structure lines, the sources with what each says, the sentences, the skipped list. Include one line `Units: Name1, Name2` listing the Lean declarations whose proof structure the thesis describes. Use declaration names from the staged proof metadata.
Final message: the sentences and the two main sources.
