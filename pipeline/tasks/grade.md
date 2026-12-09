Read-only review. Do not modify files. Put the report in your final message. Read only files in {{folder}}.

A tool turned an AI-generated Lean development (root {{root}}; units4.json is the package of its statements and proofs{{scope_context}}) into an exposition, {{assembly_in}}, and a key-insights digest, digest-v7.md. Both were written blind: from the Lean, a literature search with the configured exclusions, and model knowledge. Ground truth: key-insights.md (the insights extracted from the author's write-up by a separate reader) and sources.md (what that reader used). lit.md is the tool's own literature search. Readability does not matter (cleanup comes later); only whether the key insights are captured, correctly.

1. Exposition: for each key insight in key-insights.md: captured / buried / missed / wrong in {{assembly_in}}, with line and quote. Counts. Also any key idea the exposition states that the key omits, if true.
2. Digest: for each listed idea: (a) a key insight, (b) true and important but not in the key, (c) true but minor, (d) false or misleading. Precision = (a+b)/listed; recall = key insights present / (number of key insights); is the ranking design-first (central move first)? Does each item stand alone?
3. False reasons anywhere; claims of novelty or literature status that the sources do not support; any sign the text drew on the excluded write-up (wording or facts only it has).
4. Faithfulness of the main theorem statement and the central propositions to units4.json, in particular what the main theorem is conditional on.
5. One-paragraph verdict: would an expert understand why this proof works from the exposition? From the digest alone? What one change would most improve insight capture?
Under 2,000 words.
