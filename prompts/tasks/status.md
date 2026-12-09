# Task: exposition pilot 4, status verdicts

Work only in the current folder. Read only the files in it; do not open any other path on this machine. You may not search the web. Do the work yourself; do not spawn other agents. Log every file you read in `reads.log`.

The folder holds `premises.lean.txt` (named hypotheses of a Lean main theorem) and `spine.json` (the project's spine results: names and stripped statements). For each premise and each spine result decide its status:

- **classical**: a known theorem in the literature. Give the source (author, title or journal, year), labelled "from memory", and say whether the Lean statement matches it exactly, is a special case, or is stronger.
- **routine**: a standard estimate or computation an expert would accept without proof.
- **new**: specific to this development as far as you know.
- **no match found** is allowed and preferred to a guess.

If supplied, the folder also holds research-status.md, the current status of named conjectures from our knowledge store, dated. Use it in place of your memory where they differ. Pay particular attention to the premises: an exposition must say whether the main theorem is conditional on open conjectures or only on proven theorems stated as hypotheses.

## Output

`status.json` (name, verdict, source, match, confidence 1-3, one-line reason) and `status.md`: a table, with premises first and a one-paragraph verdict on what the main theorem is conditional on.

## Final message

The premises with verdicts and the one-paragraph conditionality verdict; counts per verdict for the spine.
