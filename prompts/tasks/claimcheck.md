# Check manuscript claims

Read numbered manuscript.md, claims.json and the staged evidence. Use no web. Read each item in context.

For each mathematical claim, identify the formal declaration or proved result. Compare its hypotheses and quantifiers one by one with the item and its context. A reader must have met each hypothesis by the time they reach the claim, in the item, the text introducing it, an earlier definition or a standing assumption. One stated only later in the paper, or only in the formal proof, is missing. Judge a display together with the sentence that introduces it. Do not repair a claim in your head and then call it supported. A missing hypothesis makes the claim false or unsupported. Include tests that violate each missing hypothesis. “Is not” or “cannot” requires proof that it never happens. Use “need not” for a property that can fail. Check that exact values are not leading terms or upper bounds.

For claims about other work, match each detail to lines in the staged notes (lit.json, lit.md, related-work.md and citations-final.md if present). Check authors, hypotheses, constants, constructions, dates and whether problems remain open. Name the file and lines. An unstaged detail or wording stronger than the evidence (snippet, abstract only, from memory) is unsupported.

Return a JSON object with a verdicts array. Give each ID one row with id, status and evidence. Use supported, false, unsupported, or no claim. Give the source, computation or counterexample, or identify the missing support. If an item makes several claims, assess each in evidence and use the least favorable applicable status.
