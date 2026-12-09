Read-only review. Do not modify files. Put the report in your final message and nowhere else. Read only files in {{folder}}.

{{assembly_in}} is an exposition of a Lean development (root {{root}}). units4.json is the Lean package: statements and proofs of the root and every lemma it uses (large; use rg/jq).

Audit the exposition's local logic. Check every claim of these three kinds against the Lean and against the mathematics:
1. Quantifiers: for all / there exists, their order, "eventually", "sufficiently large", "some" vs "every", uniformity in a parameter.
2. Necessity and sufficiency: "necessary", "sufficient", "iff", "only if", "needs", "requires", "forces", "would fail without".
3. Signs and vanishing: nonnegative, positive, negative, nonzero, "vanishes", "leaves a singularity", direction of an inequality.
For each claim that is wrong or overstated: line number, exact quote, what is actually true (cite the Lean declaration, or give the counterexample or computation), and severity: "breaks the argument as written" or "local: the proof still goes through". Be strict, but report a claim only when you can show it is wrong; do not report style, notation or missing detail.
Then give counts: claims of each kind you checked, and how many were correct. Under 1,500 words.
